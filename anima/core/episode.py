"""Crash-safe wake episode runner for Anima beings.

Every model step and tool call is persisted to SQLite immediately. If the process
stops mid-waking, the next run resumes cleanly without re-executing unfinished tools.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import re
import sqlite3
import time
from contextlib import nullcontext, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import Config
from ..memory.recall import MemoryEngine, cut_out, said_in
from ..providers.base import ProviderError
from ..providers.router import ModelRouter
from ..store import Store, utc_now
from ..tools.documents import MAX_STATIC_IMAGE_BYTES, media_file, write_private_bytes
from ..tools.registry import NO_ACCOUNT, ToolContext, _parse_bool, as_meant, available_tools, execute_tool, file_named, not_done, only_looks, sleep_decision, sleep_problem
from ..tools.web import contains_likely_secret, redact_all_secrets, scrub_url_credentials
from .being import BeingRoom
from .habits import cut_short
from .charter import (
    FORMER_LIFE_PARTNER_GUIDANCE,
    RECENT_CONVERSATION_LIMIT,
    _format_elapsed,
    _image_attachment_hints,
    _inbox_images,
    _wake_time,
    alarm_ahead,
    alarm_holds,
    plan_is_due,
    build_system_prompt,
    home_guidance,
    build_wake_message,
    delivered_creator_messages,
    signal_entries,
    signal_title,
)
from .plans import left_out, own_words, restates, says_again, time_words, with_hour
from .tasks import TaskContinuityManager, detect_infra_error
from .scheduled_events import ScheduledEventManager

log = logging.getLogger("anima.episode")


VISUAL_OBSERVATION = "(Visual observation attached from your tool call.)"

ANSWERED_TRIGGERS = ("creator", "birth", "briefing", "urgent_signal")  # wakings in which the creator expects to hear from her
INBOX_HEADER = "(Home) New message(s) arrived while you are awake:"
ALERTS_HEADER = "(Home) This has come up while you are awake:"
_CUT_OFF = frozenset({"length", "max_tokens", "max_output_tokens", "incomplete", "model_context_window_exceeded"})  # why a reply ended, in the words of the services
_SPOILED = frozenset({"malformed_function_call", "malformed_response", "unexpected_tool_call"})  # Gemini has got lost in a call of its own
_CALL_AS_TEXT = re.compile(r"<tool_call>|<function=\w|\[TOOL_CALLS\]|\[TOOL_REQUEST\]|<\|channel\|>commentary to=|```tool_code")  # what a server hands on if it cannot read a call
QUIET = "Quiet waking."
REFUSED_WHOLE = "The model refused the whole request"
LETTER_COMMAND = re.compile(r"[\s`*]*/message_creator[`*]*(?::[`*]*\s*|\s+)")  # small models set it as code, or with a colon
LETTER_OFFER = (  # as earlier builds have made it, see _upgrade_turn()
    "(Home) Your previous text was recorded as private inner thought. "
    "If you want to speak to your creator, call `message_creator`. "
    "If tool calls are unavailable, you may instead start your next reply "
    "with `/message_creator ` followed only by the letter you want to send. "
    "You can also call `sleep` or simply stay silent."
)


def _scrub_web_tool_args(tool_name: str, args: Any, *, secret: str = "") -> Any:
    if tool_name not in ("web_search", "read_page") or not isinstance(args, dict):
        return args
    cleaned = dict(args)
    if tool_name == "web_search" and "query" in cleaned:
        q = str(cleaned["query"] or "")
        cleaned["query"] = "[REDACTED_SECRET_QUERY]" if contains_likely_secret(q, secret) else redact_all_secrets(q, secret)
    if tool_name == "read_page" and "url" in cleaned:
        cleaned["url"] = scrub_url_credentials(str(cleaned["url"] or ""), secret)
    return cleaned


def _load_message_images(rows: list[dict[str, Any]], home: Path, *, max_images: int = 4) -> list[dict[str, str]]:
    images: list[dict[str, str]] = []
    for m in rows:
        try:
            atts = json.loads(m.get("attachments") or "[]")
        except Exception:
            atts = []
        for att in atts:
            if len(images) >= max_images:
                return images
            # HEIC, TIFF and SVG are kept as documents. With one of them most models refuse the whole request.
            if isinstance(att, dict) and str(att.get("mime_type", "")).startswith("image/") and att.get("path") and att.get("kind") != "document":
                p = media_file(home, str(att["path"]))
                if p.exists() and p.is_file() and p.stat().st_size <= MAX_STATIC_IMAGE_BYTES:
                    images.append({
                        "mime_type": att["mime_type"],
                        "data_b64": base64.b64encode(p.read_bytes()).decode("ascii"),
                    })
    return images


def _follow_up_wake(
    c: sqlite3.Connection, being_id: str, now: str, *, backoff_after: tuple[int, set[int]] | None = None,
) -> str | None:
    """Preserve concurrent arrivals, but defer the alert backlog during provider backoff."""
    message_id, prior_signals = backoff_after or (0, set())
    unread = c.execute(
        "SELECT 1 FROM messages WHERE recipient_type='being' AND recipient_id=? AND read_at IS NULL "
        "AND requests_wake=1 AND id>? LIMIT 1",
        (being_id, message_id),
    ).fetchone()
    if unread:
        return now
    urgent = c.execute(
        "SELECT id FROM life_signals WHERE being_id=? AND severity='urgent' "
        "AND consumed_at IS NULL AND episode_id IS NULL", (being_id,),
    )
    return now if any(row["id"] not in prior_signals for row in urgent) else None


def _drain_mid_episode_messages(
    store: Store, being_id: str, episode_id: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    """Atomically fetch and mark unread messages that arrived while a being is mid-waking.

    Clears `beings.wake_requested_at` ONLY if no unread messages remain after draining,
    preventing both lost messages and redundant follow-up wakes.
    """
    now = utc_now()
    with store.tx() as c:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT m.*, b.name AS sender_name FROM messages m "
                "LEFT JOIN beings b ON b.id = m.sender_id "
                "WHERE m.recipient_type = 'being' AND m.recipient_id = ? AND m.read_at IS NULL "
                "ORDER BY m.id ASC LIMIT 200",
                (being_id,),
            ).fetchall()
        ]
        if len(rows) > 5:  # what he writes while she works always reaches her
            # Letters that have piled up in a pause are more than a model takes at once, and the rest gets another waking.
            # A forwarded chat is as many, but short ones, and belongs together.
            count, size = c.execute("SELECT COUNT(*), COALESCE(SUM(length(content)), 0) FROM messages WHERE recipient_type = 'being' AND recipient_id = ? "
                                    "AND read_at >= (SELECT started_at FROM episodes WHERE id = ?)", (being_id, episode_id)).fetchone()
            sizes = itertools.accumulate((len(r["content"]) for r in rows), initial=size)
            next(sizes)
            rows = [r for n, (r, so_far) in enumerate(zip(rows, sizes), count + 1) if n <= 40 or so_far <= 24_000]
        if not rows:
            return [], [], False
        ids = tuple(int(r["id"]) for r in rows)
        placeholders = ",".join("?" for _ in ids)
        c.execute(
            f"UPDATE messages SET read_at=?, read_episode_id=? WHERE id IN ({placeholders})",
            (now, episode_id, *ids),
        )
        if episode_id is not None and any(not r["habit_eligible"] for r in rows):
            c.execute("UPDATE episodes SET habit_eligible=0 WHERE id=?", (episode_id,))
        if not _follow_up_wake(c, being_id, now):
            c.execute("UPDATE beings SET wake_requested_at = NULL WHERE id = ?", (being_id,))
    images = _load_message_images(rows, store.db_path.parent, max_images=4)
    has_voice = any(r.get("sender_type") == "creator" and r.get("channel") == "telegram_voice" for r in rows)
    return rows, images, has_voice


def _last_wake_end(store: Store, being_id: str, before: int = 2**63 - 1) -> str:
    row = store.query_one(
        "SELECT ended_at FROM episodes WHERE being_id=? AND id<? AND trigger!='dream' "
        "AND status IN ('done','failed') AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 1",
        (being_id, before),
    )
    return str(row["ended_at"] or "") if row else ""


def _inspected_message_image_ids(store: Store, being_id: str, *, limit: int = 30) -> set[int]:
    """Return message IDs whose images were already inspected in recent episodes."""
    ids: set[int] = set()
    rows = store.query(
        "SELECT messages FROM episodes WHERE being_id = ? AND trigger != 'dream' ORDER BY id DESC LIMIT ?",
        (being_id, max(1, int(limit))),
    )
    for row in rows:
        try:
            msgs = json.loads(row.get("messages") or "[]")
        except (TypeError, json.JSONDecodeError):
            continue
        pending = {}
        attached = set()
        observed = False
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "user" and msg.get("text") == VISUAL_OBSERVATION:
                observed = True
            if msg.get("role") == "assistant":
                if observed:
                    ids.update(attached)
                pending.clear()
                attached.clear()
                observed = False
                for call in msg.get("tool_calls") or []:
                    if not isinstance(call, dict) or call.get("name") != "view_message_image":
                        continue
                    try:
                        mid = int((call.get("arguments") or {}).get("message_id") or 0)
                    except (TypeError, ValueError, AttributeError):
                        continue
                    if mid > 0 and call.get("id"):
                        pending[call["id"]] = mid
                    elif mid > 0 and "id" not in call:  # pre-checkpoint archive
                        ids.add(mid)
            elif msg.get("role") == "tool":
                mid = pending.pop(msg.get("tool_call_id"), None)
                if mid and not msg.get("failed", not_done(str(msg.get("content") or ""))):
                    attached.add(mid)
    return ids


_EXIT_SELF_RE = re.compile(
    r"(?:^|[.!…]\s+)(?:"
    r"i(?:['’]m|\s+am)\s+(?:leaving(?:\s+the\s+(?:room|chat))?|signing\s+off|heading\s+out|"
    r"stepping\s+away|going\s+to\s+leave)(?:\s+(?:now|for\s+now))?|"
    r"(?:я\s+)?(?:вже\s+)?(?:виходжу|піду|пішов|пішла|залишаю\s+(?:кімнату|чат|зал))|"
    r"(?:wychodzę|uciekam|kończę\s+rozmowę)"
    r")(?=$|[,!.…])",
    re.IGNORECASE,
)
_FAREWELL_RE = re.compile(
    r"(?:^|[.!…]\s+)(?:"
    r"bye|goodbye|see\s+you|take\s+care|farewell|good\s+night|"
    r"бувай(?:те)?|до\s+зустрічі|до\s+побачення|гарного\s+(?:дня|вечора)|на\s+добраніч|па-?па|"
    r"do\s+zobaczenia|pa|dobranoc|trzymaj\s+się"
    r")\b",
    re.IGNORECASE,
)


def detect_exit_intent(messages: list[dict[str, Any]]) -> dict[str, bool]:
    """Detect whether recent assistant outbound messages declare leaving a visit/session.

    Returns flags:
    - `explicit_exit`: resident explicitly announced leaving
    - `double_farewell`: two consecutive farewell turns without `?` and without new inbound
    - `should_exit`: True when either condition holds
    """
    explicit = False
    consecutive_farewells = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        text = str(msg.get("text") or "").strip()
        if role == "user":
            consecutive_farewells = 0
            explicit = False
            continue
        if role != "assistant" or not text:
            continue
        statement = "?" not in text and "？" not in text
        explicit = statement and bool(_EXIT_SELF_RE.search(text))
        if statement and _FAREWELL_RE.search(text):
            consecutive_farewells += 1
        else:
            consecutive_farewells = 0
    double_fw = consecutive_farewells >= 2
    return {
        "explicit_exit": explicit,
        "double_farewell": double_fw,
        "should_exit": explicit or double_fw,
    }


_REPLAYABLE_TOOLS = frozenset({"message_creator", "task_control", "sleep"})


def _operation_id(name: str, arguments: dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(json.dumps([name, arguments], sort_keys=True).encode()).hexdigest()


def _format_mid_episode_inbox(
    rows: list[dict[str, Any]],
    zone: Any = None,
    *,
    include_image_hints: bool = True,
    context_label: str = "",
) -> str:
    if context_label:
        ctx_name = str(context_label).strip().capitalize()
        header = (
            f"({ctx_name}) New message(s) arrived from the creator while you are working — "
            "reply briefly via `message_creator` right away if appropriate, incorporate any instructions, "
            "and continue your current task without losing context or session:"
        )
    else:
        header = INBOX_HEADER
    lines = [header]
    for m in rows:
        stype = str(m.get("sender_type") or "")
        if stype == "creator":
            sender = "Creator"
        elif stype == "peer":
            sender = f"Remote Peer ({m.get('sender_id') or 'peer'})"
        else:
            sender = f"Being ({m.get('sender_name') or m.get('sender_id')})"
        images = _inbox_images(m)
        id_bit = f", message #{m['id']}" if (images and m.get("id") is not None) else ""
        if not include_image_hints:
            images = ""
        lines.append(f"- From **{sender}** ({_wake_time(str(m.get('created_at') or ''), zone)}, via {m.get('channel') or 'web'}{id_bit}):\n  {m.get('content') or ''}{images}")
    return "\n".join(lines)


def _drain_mid_episode_alerts(
    store: Store, monitors: Any, being_id: str, episode_id: int, zone: Any, *, deferred: tuple[int, ...] = (),
) -> list[str]:
    """Urgent alerts that have come up since she woke. A meeting does not wait until a long waking is over.

    Reserved for the time of one request. A briefing or a check-in gets a waking of its own.
    """
    waiting = ("being_id=? AND severity='urgent' AND consumed_at IS NULL AND episode_id IS NULL AND category NOT IN ('briefing','life_checkin')")
    with store.tx() as c:
        if not c.execute(f"SELECT 1 FROM life_signals WHERE {waiting} LIMIT 1", (being_id,)).fetchone():
            return []
        monitors.dismiss_disabled_prompts()  # the meeting may be over, or the calendar removed
        new = {row["id"] for row in c.execute(f"SELECT id FROM life_signals WHERE {waiting}", (being_id,))}
        new.difference_update(deferred)
        entries = signal_entries([s for s in monitors.unconsumed_signals(being_id, limit=100) if s["id"] in new], zone)
        c.executemany("UPDATE life_signals SET episode_id=? WHERE id=?", [(episode_id, signal_id) for signal_id, _ in entries])
    return [entry for _, entry in entries]


def _legacy_letters(store: Store, episode_id: int, turns: list[dict[str, Any]]) -> list[int]:
    if not turns or turns[-1]["role"] not in ("assistant", "tool"):
        return []
    pos = next((i for i in reversed(range(len(turns))) if turns[i]["role"] == "assistant"), None)
    if pos is None:
        return []
    results = {t["tool_call_id"] for t in turns[pos + 1:] if t["role"] == "tool"}
    pending = [i for i, tc in enumerate(turns[pos].get("tool_calls") or [])
               if tc["name"] == "message_creator" and tc["id"] not in results]
    if not pending:
        return []
    accounted = set()
    for turn in turns:
        if turn.get("role") == "tool" and turn.get("tool_name") == "message_creator":
            match = re.search(r"\(message #(\d+)\)\.$", str(turn.get("content", "")))
            if match:
                accounted.add(int(match[1]))
    unclaimed = [r["content"] for r in store.query(
        "SELECT id, content FROM messages WHERE episode_id=? AND recipient_type='creator' ORDER BY id", (episode_id,),
    ) if r["id"] not in accounted]
    retry = []
    calls = turns[pos]["tool_calls"]
    for index in pending:
        args = calls[index]["arguments"]
        text = str(args.get("text") or "").strip()
        if text in unclaimed:
            unclaimed.remove(text)
        elif not text and args.get("file_path") and unclaimed:
            # Older attachment-only letters have a generated display label.
            unclaimed.pop(0)
        else:
            retry.append(index)
    return retry


def _mark_interrupted_tools(messages: list[dict[str, Any]], pending: list[int]) -> list[dict[str, Any]]:
    """If a previous run crashed after saving assistant tool_calls, mark missing results."""
    if not messages:
        return messages
    last_assistant_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "assistant":
            last_assistant_idx = i
            break
    if last_assistant_idx == -1:
        return messages
    tcalls = messages[last_assistant_idx].get("tool_calls") or []
    if not tcalls:
        return messages
    answered = {
        m.get("tool_call_id")
        for m in messages[last_assistant_idx + 1:]
        if m.get("role") == "tool"
    }
    for index, tc in enumerate(tcalls):
        if index not in pending and tc["id"] not in answered:
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "tool_name": tc["name"],
                "content": "(Interrupted by restart before result was recorded; do not assume whether it completed.)",
            })
    return messages


def _model_candidates(being: dict[str, Any], config: Config, trigger: str) -> list[str]:
    """Build ordered failover list depending on whether this is a live conversation or autonomous background wake."""
    primary = str(being.get("model") or config.default_model or "").strip()
    # Home defaults are copied at creation. Empty roles are deliberately off.
    bg = str(being.get("background_model") or "").strip()
    fb = str(being.get("fallback_model") or "").strip()
    if trigger == "schedule":
        ordered = [bg or primary, fb, primary]
    else:
        ordered = [primary, fb, bg]
    return [m for m in dict.fromkeys(ordered) if m]


def _upgrade_turn(
    store: Store, memory: MemoryEngine, config: Config, being: dict[str, Any], running: dict[str, Any], turns: list[dict[str, Any]],
) -> dict[str, Any]:
    """Recover pre-resume_state prompts, including acknowledged inbox batches."""
    bid = being["id"]
    rows = store.query(
        "SELECT m.*, b.name AS sender_name FROM messages m LEFT JOIN beings b ON b.id=m.sender_id "
        "WHERE recipient_type='being' AND recipient_id=? AND (read_episode_id=? OR read_at>=?) ORDER BY m.id",
        (bid, running["id"], running["started_at"]),
    )
    trigger = running["trigger"]
    voice = False
    first = turns[0].get("text", "") if turns else ""
    # Match newest letters first, consuming each occurrence once. Two
    # identical texts can have the same legacy timestamp down to the minute.
    # User turns for visual observations and wrap-up are not inbox batches.
    last_reply = max((i for i, t in enumerate(turns) if t["role"] == "assistant"), default=0)
    batches = {i: t["text"][len(INBOX_HEADER):] for i, t in enumerate(turns)
               if t["role"] == "user" and t.get("text", "").startswith(INBOX_HEADER + "\n")}
    batches[0] = first.partition("## Unread Messages")[2]
    order = sorted(batches, reverse=True)
    initial = []
    reservations = []
    zones = (None, config.get_timezone())
    aliases: dict[str, set[str]] = {}
    for row in reversed(rows):
        variants = [row]
        if row["sender_type"] == "being":
            # The legacy prompt used the display name at delivery. Only
            # accept names from this sender's own identity history.
            sender_id = row["sender_id"]
            if sender_id not in aliases:
                aliases[sender_id] = {sender_id}
                for past in store.query(
                    "SELECT identity_snapshot FROM identity_history WHERE being_id=? AND section IN ('birth','name')",
                    (sender_id,),
                ):
                    name = json.loads(past["identity_snapshot"]).get("name")
                    if name:
                        aliases[sender_id].add(name)
            variants.extend(dict(row, sender_name=name) for name in aliases[sender_id] if name != row["sender_name"])
        entries = {
            _format_mid_episode_inbox([variant], zone, include_image_hints=hints).removeprefix(INBOX_HEADER)
            for variant in variants for zone in zones for hints in (True, False)
        }
        matched = None
        for index in order:
            batch = batches[index]
            if not batch:
                continue
            for entry in sorted(entries, key=len, reverse=True):
                pos = batch.rfind(entry)
                if pos < 0:
                    continue
                suffix = batch[pos + len(entry):]
                if not suffix or suffix.startswith("\n- From **") or (index == 0 and suffix.startswith("\n\n## ")):
                    batches[index] = batch[:pos]
                    matched = index
                    break
            if matched is not None:
                break
        reserved = row["read_episode_id"] == running["id"]
        in_prompt = matched == 0 or (reserved and not running["steps"])
        if in_prompt:
            initial.append(row)
        if (in_prompt and not running["steps"]) or (matched is not None and matched > last_reply):
            reservations.append(row["id"])
        if row["sender_type"] == "creator":
            if matched or (reserved and running["steps"]):
                trigger = "creator"
            if reserved or matched is not None:
                voice |= row["channel"] == "telegram_voice"
    initial.reverse()
    resume = {"trigger": trigger, "voice": voice, "legacy_reservations": reservations}
    if turns and turns[-1] == {"role": "user", "text": LETTER_OFFER}:
        resume["offer_step"] = running["steps"]

    # Legacy profiles and letters both contain unrestricted Markdown. There
    # is no safe delimiter. Recompose only this ambiguous first turn from
    # durable inputs, retaining images and all later calls and tool results.
    if "\n\n## Creator Rhythm & Preferences\n" in first and FORMER_LIFE_PARTNER_GUIDANCE in running["system_prompt"]:
        signals = store.query(
            "SELECT * FROM life_signals WHERE being_id=? AND episode_id=? "
            "ORDER BY CASE severity WHEN 'urgent' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id",
            (bid, running["id"]),
        )
        # The old runner acknowledged notices before its first provider call.
        # Only the generated preamble can contain them. Never scan free-form
        # letters or a saved profile for a heading that might be quoted there.
        note = ""
        preamble = re.match(r"^It is [^\n]+\n(?:Time sense: [^\n]+\n)?\n## Updated While You Slept\n", first)
        if preamble:
            note = re.split(r"\n(?:\n## |Last waking \(#|Intention you left yourself: |This is your very first waking\.)",
                            first[preamble.end():], maxsplit=1)[0].strip()
        cutoff = min((m["id"] for m in initial), default=2**63 - 1)
        recent = store.query(
            "SELECT * FROM messages WHERE id < ? AND created_at <= ? AND (episode_id IS NULL OR episode_id != ?) "
            "AND ((sender_type='creator' AND recipient_id=? AND read_at IS NOT NULL) "
            "OR (sender_id=? AND recipient_type='creator')) ORDER BY id DESC LIMIT ?",
            (cutoff, running["started_at"], running["id"], bid, bid, RECENT_CONVERSATION_LIMIT),
        )
        last = store.query_one(
            "SELECT * FROM episodes WHERE being_id=? AND id<? AND status='done' AND trigger!='dream' "
            "ORDER BY id DESC LIMIT 1", (bid, running["id"]),
        )
        turns[0]["text"] = build_wake_message(
            being=being, zone=config.get_timezone(), trigger=running["trigger"], unread_messages=initial, life_signals=signals,
            recent_memories=memory.recent_memories(bid, limit=6), associative_memories=[],
            pending_relationships=[], last_episode=last, release_note=note, recent_conversation=recent[::-1],
            birth_wish=json.loads(being["identity"]).get("birth_wish", ""),
            task_context=TaskContinuityManager(store).render_for_context(bid),
            last_wake_ended_at=_last_wake_end(store, bid, running["id"]),
        )
    return resume


def _recorded_sleep(turns: list[dict[str, Any]], default_hours: float) -> dict[str, Any] | None:
    """Old snapshots kept tool results but did not checkpoint sleep decisions."""
    completed = {}
    for turn in reversed(turns):
        if turn.get("role") == "user" and turn.get("text") == VISUAL_OBSERVATION and turn.get("images"):
            continue
        if turn.get("role") == "tool":
            if turn.get("tool_name") == "sleep" and str(turn.get("content", "")).startswith("Going to sleep now."):
                match = re.search(r"Next scheduled waking in ([0-9.]+) hours\.", turn["content"])
                completed[turn["tool_call_id"]] = float(match[1]) if match else default_hours
        elif turn.get("role") == "assistant":
            for call in reversed(turn.get("tool_calls") or []):
                if call["name"] == "sleep" and call["id"] in completed:
                    return sleep_decision(call["arguments"], completed[call["id"]])
            break
        else:
            break
    return None


def _letter_in(text: str) -> str:
    """The letter that she has written as text, after `/message_creator`."""
    command = LETTER_COMMAND.match(text)
    letter = text[command.end():].strip() if command else ""
    if letter and (ticks := command[0].count("`")) % 2 and letter.endswith("`" * ticks):  # the code ends after the letter
        letter = letter[:-ticks].rstrip()
    return letter


def _questions(letters: list[dict[str, Any]]) -> int:
    """How many letters of the creator want an answer of their own. What he has sent within two minutes, like an album, is one thing, and two are enough to ask for."""
    def written(letter: dict[str, Any]) -> datetime:
        with suppress(ValueError, TypeError):  # those of a whole night arrive at once, see written_earlier()
            return datetime.fromisoformat(re.search(r"^\[Written on ([\d-]{10} [\d:]{5})", letter["content"], re.MULTILINE)[1] + "+00:00")
        return datetime.fromisoformat(letter["created_at"].replace("Z", "+00:00"))

    times = [written(m) for m in letters if m["sender_type"] == "creator"]
    return min(2, sum(not n or abs(at - times[n - 1]) > timedelta(minutes=2) for n, at in enumerate(times)))


IN_DOUBT = " (Written before it was clear that another call of the same reply had failed or was cut off.)"


def _apart(one: str, other: str) -> float:
    """The minutes between two times."""
    return abs((datetime.fromisoformat(one) - datetime.fromisoformat(other)).total_seconds()) / 60


def _in_doubt(decision: dict[str, Any]) -> dict[str, Any]:
    """If she says no more, her plan for the night holds, and her account of the day too. But something of it may not be so."""
    return {**decision, "summary": f"{decision['summary']}{IN_DOUBT}" if decision["summary"] != NO_ACCOUNT else ""}


def _deliver_letter(ctx: ToolContext, resume: dict[str, Any]) -> None:
    """Retire the durable explicit instruction only with the resulting outbound row."""
    with ctx.store.tx() as c:
        result = execute_tool(ctx, "message_creator", {"text": resume["pending_letter"]})
        if not ctx.messaged_creator:
            raise RuntimeError(result)
        del resume["pending_letter"]
        resume["messaged"] = True
        c.execute("UPDATE episodes SET resume_state=? WHERE id=?", (json.dumps(resume), ctx.episode_id))


def _shorten(text: str, limit: int, note: str) -> str:
    head = text[:limit].rstrip()
    for tag in ("untrusted_external_content", "untrusted_document_content", "untrusted_peer_message", "untrusted_web_content"):
        if head.count(f"<{tag}") > head.count(f"</{tag}>"):  # left open, it would swallow what follows
            head += f"\n</{tag}>"
    return f"{head}\n…[{note}]"


def _keep_letter(room: Path, message_id: int, text: str) -> list[str]:
    """Save a letter in her room, in parts that `room_file` can open. Returns their names."""
    size = len(text)
    if len(text.encode("utf-8")) > BeingRoom.MAX_FILE_BYTES:
        size = BeingRoom.MAX_FILE_BYTES // 4  # characters, which take four bytes at most
    parts = [text[i:i + size] for i in range(0, len(text), size)]
    names = []
    for n, part in enumerate(parts, 1):
        names.append(f"letters/received_{message_id}{f'_part{n}' if len(parts) > 1 else ''}.txt")
        data = part.encode("utf-8")
        try:
            write_private_bytes(room / names[-1], data, exclusive=True)
        except FileExistsError:  # from an earlier attempt, which may have been cut off
            if (room / names[-1]).stat().st_size < len(data):
                write_private_bytes(room / names[-1], data)
    return names


def _lighter(
    store: Store, config: Config, being_id: str, episode_id: int, messages: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """A conversation the model has refused, without pictures and with long letters and tool results cut short.

    None if there is nothing to leave out, so that the refusal must have another reason. The database and the
    media folder keep everything.
    """
    letters = store.query(  # also those that an earlier reply has acknowledged
        "SELECT id, content, attachments FROM messages WHERE recipient_type='being' AND recipient_id=? "
        "AND read_at >= (SELECT started_at FROM episodes WHERE id=?) ORDER BY id", (being_id, episode_id))
    long_letters = sum(len(m["content"]) > 800 for m in letters)
    letter_limit = max(800, min(4_000, 16_000 // max(1, long_letters)))
    last_reply = max((i for i, turn in enumerate(messages) if turn["role"] == "assistant"), default=-1)
    lighter = []
    for i, turn in enumerate(messages):
        turn = dict(turn)
        shown = [m for m in letters if m["content"] and m["content"] in turn.get("text", "")]
        pictures = len(turn.pop("images", None) or [])
        for m in sorted(shown, key=lambda m: -len(m["content"])):  # one letter can be a part of another
            if len(m["content"]) > letter_limit:
                kept = ", ".join(f"`{name}`" for name in _keep_letter(config.rooms_dir / being_id, m["id"], m["content"]))
                turn["text"] = turn["text"].replace(m["content"], _shorten(
                    m["content"], letter_limit,
                    f"the model refused this letter of {len(m['content']):,} characters; all of it is in your room: {kept}"))
        if pictures:
            ids = [m["id"] for m in shown if _image_attachment_hints(m["attachments"], m["id"])]
            turn["text"] += (
                f"\n\n(Home) The model refused the request with {pictures} picture{'s' * (pictures > 1)}, so you cannot see "
                "them now. Say so if they matter."
                + "".join(f" `view_message_image(message_id={mid})` tries again." for mid in ids))
        if turn["role"] == "tool":
            limit = 4_000 if i > last_reply else 600
            if len(turn["content"]) > limit:
                turn["content"] = _shorten(turn["content"], limit, "cut short: the conversation was too long for the model")
        lighter.append(turn)
    return lighter if lighter != messages else None


def _was_cut(reply: Any) -> bool:
    return str(reply.stop_reason or "").strip().lower() in _CUT_OFF


def _was_spoiled(reply: Any) -> bool:
    return str(reply.stop_reason or "").strip().lower() in _SPOILED or not reply.tool_calls and bool(_CALL_AS_TEXT.search(reply.text))


def _in_use(store: Store, model_spec: str, days: int = 2) -> bool:
    """This model has worked here lately. A backup can be entered and yet always be off."""
    provider, _, name = model_spec.partition("@")[0].partition(":")
    key = f"{provider}:" if name == "auto" else f"{provider}:{name}@"  # `auto` is saved as the model that it stood for
    # Counted from the last waking, as nobody may have been awake since the weekend.
    return bool(store.query_one("SELECT 1 FROM episodes WHERE steps > 0 AND substr(model || '@', 1, ?) = ? AND julianday(started_at) >= "
                                "(SELECT julianday(MAX(started_at)) - ? FROM episodes WHERE steps > 0) LIMIT 1", (len(key), key, days)))


def _who_is_away(
    store: Store, router: ModelRouter, candidates: list[str], system: str, tools: list[dict[str, Any]], exc: Exception, *, first: bool = False,
) -> str:
    """Whether the models that work here turn down everybody or only this conversation: "all" are away, "some", or "" none."""
    if not isinstance(exc, ProviderError):
        return ""
    failures = exc.failures or [(spec, exc) for spec in candidates[:1]]
    answers = []
    # The computer with her main model can have been off for a long weekend, while a backup went on with her wakings.
    used = [failure for failure in failures if _in_use(store, failure[0], 7 if failure[0] in candidates[:1] else 2)]
    # A backup that was never needed before has objected to her first request. So it is there, if it does not turn down everybody.
    untried = [failure for failure in failures if first and failure not in used and failure[1] and failure[1].status in (400, 413, 422)]
    for spec, error in used + untried or failures[:1]:
        if error is not None and error.unreachable:
            answers.append(False)
            continue
        # An outage can show as any error, so ask. If the model was too slow, a short question tells more than a long one.
        slow = error is not None and error.status == 408
        try:
            router.complete_with_failover(
                [spec], system="" if slow else system, messages=[{"role": "user", "text": "(Home) Connection check. Reply with OK."}],
                tools=[] if slow else tools, max_tokens=256, may_cut=True, **({"timeout": 60.0} if slow else {}))
            answers.append(True)
        except Exception:
            if (spec, error) not in untried:
                answers.append(False)
    return "all" if not any(answers) else "" if all(answers) else "some"


def _how_it_ended(store: Store, being_id: str, episode: dict[str, Any], further: int = 2) -> str:
    """What she is told about her last waking, and about those before it if they were given up. Nothing else tells her: she cannot read her journal."""
    if episode["status"] == "failed":  # given up in the middle, and all that she had read in it counts as read
        came = [f"letter #{m['id']} from {m['name'] or m['sender_id']} (`recall` finds it as 'message #{m['id']}')" for m in store.query(
            "SELECT m.id, m.sender_id, b.name FROM messages m LEFT JOIN beings b ON b.id = m.sender_id WHERE m.recipient_type = 'being' "
            "AND m.recipient_id = ? AND m.read_at BETWEEN ? AND ? ORDER BY m.id", (being_id, episode["started_at"], episode["ended_at"]))]
        came += [signal_title(row) for row in store.query(
            "SELECT title FROM life_signals WHERE episode_id = ? AND consumed_at IS NOT NULL ORDER BY id", (episode["id"],))]
        wrote = [f"message #{m['id']} to {'your creator' if m['recipient_type'] == 'creator' else m['name'] or m['recipient_id']}" for m in store.query(
            "SELECT m.id, m.recipient_type, m.recipient_id, b.name FROM messages m LEFT JOIN beings b ON b.id = m.recipient_id WHERE m.sender_type = 'being' "
            "AND m.sender_id = ? AND (m.episode_id = ? OR m.recipient_type = 'peer' AND m.created_at BETWEEN ? AND ?) ORDER BY m.id",
            (being_id, episode["id"], episode["started_at"], episode["ended_at"]))]
        why = cut_short(episode["summary"] or "", 200).rstrip(".")
        before = store.query_one("SELECT id, started_at, ended_at, status, steps, summary, messages FROM episodes WHERE being_id = ? AND id < ? "
                                 "AND (status = 'done' OR status = 'failed' AND steps > 0) AND trigger != 'dream' ORDER BY id DESC LIMIT 1",
                                 (being_id, episode["id"])) if further else None
        return (f"it broke off after step {episode['steps']}. {why}. Look what is still to be done."
                + (f" In it you had read: {'; '.join(came)}." if came else "") + (f" You had written: {', '.join(wrote)}." if wrote else "")
                + (f" The waking before it: {_how_it_ended(store, being_id, before, further - 1)}" if before else ""))
    account = str(episode["summary"] or "")
    if account == QUIET or account.endswith(IN_DOUBT):  # she has not called `sleep`, or not again. The journal keeps her inner words out of its summary
        with suppress(ValueError, TypeError, KeyError):  # damaged
            thoughts = [turn["text"] for turn in json.loads(episode["messages"]) if turn["role"] == "assistant" and str(turn.get("text") or "").strip()]
            if thoughts:
                return f"{'it ended without `sleep`.' if account == QUIET else account} Your last thought was: {cut_out(thoughts[-1], 0, 600)}"
    return account


def _goes_on_later(store: Store, episode_id: int, resume: dict[str, Any], exc: Exception, *, away: str) -> bool:
    """True if a conversation that broke down should be resumed after a rest.

    The letters and signals she has read by then exist only in this conversation, so ending it would lose them.
    While the provider is away there is no limit. Otherwise the conversation itself may be the reason, and it must
    not keep newer letters waiting for ever: it gets three more attempts at each step, or one if it is likely to be
    too large, not counting two hours for another model that is away and may take it. If the reason is not the
    provider, a tool can be repeated each time, so there are ten attempts in all.
    """
    # A stalled Responses stream used to be a 502. A non-retryable 408
    # stops immediate provider retries, but a saved tool turn still deserves
    # the usual bounded recovery after backoff.
    short_retry = getattr(exc, "status", None) in (400, 413, 422) or (
        isinstance(exc, ProviderError) and exc.status == 408 and exc.retryable)
    limit = 1 if short_retry else 3
    with store.tx() as c:
        saved = c.execute("SELECT steps, resume_state FROM episodes WHERE id = ?", (episode_id,)).fetchone()
        resume = json.loads(saved["resume_state"]) or resume
        if resume.get("pending_letter") or resume.get("sleep") or resume.get("local_calls"):
            # Finishing a committed letter or sleep never repeats a provider step.
            return True
        if not saved["steps"]:
            return False
        again = resume.get("broke_at") == saved["steps"]
        breaks = resume.get("breaks", 1) if again else 0
        in_all = resume.get("breaks_in_all", breaks)
        since = resume.get("broke_since") if again else None
        waited = datetime.now(timezone.utc) - datetime.fromisoformat(since or utc_now())
        if away != "all" and not (away == "some" and waited < timedelta(hours=2)):
            breaks += 1
            in_all += not isinstance(exc, ProviderError)
            if breaks > limit or in_all > 10:
                return False
        resume = {**resume, "broke_at": saved["steps"], "breaks": breaks, "breaks_in_all": in_all, "broke_since": since or utc_now()}
        c.execute("UPDATE episodes SET resume_state = ? WHERE id = ?", (json.dumps(resume), episode_id))
        return True


def run_episode(
    *,
    store: Store,
    memory: MemoryEngine,
    router: ModelRouter,
    config: Config,
    being_id: str,
    trigger: str = "schedule",
    pending_trigger: Callable[[str], str | None] | None = None,
    signal_id: int | None = None,
    animals: Any = None,
    feeds: Any = None,
    computer: Any = None,
    browser: Any = None,
    connectors: Any = None,
    mcp: Any = None,
    monitors: Any = None,
    approvals: Any = None,
    subagents: Any = None,
    federation: Any = None,
    habits: Any = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    more_letters_expected: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """Run (or resume) a single wake episode for a being."""
    being = store.query_one("SELECT * FROM beings WHERE id = ?", (being_id,))
    if not being:
        raise ValueError(f"Being not found: {being_id}")

    now = utc_now()
    state = json.loads(being["state"])
    identity = json.loads(being["identity"])

    # Check for an interrupted running episode to resume
    running = store.query_one(
        "SELECT * FROM episodes WHERE being_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1",
        (being_id,),
    )

    # A concurrent request deserves a fresh wake. Snapshot both queues at
    # once so a backlog already present cannot cause an endless retry loop.
    # A returned delegation can bring an old ID into this resident's queue.
    with store.tx() as c:
        last_message = c.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        prior_signals = {row["id"] for row in c.execute(
            "SELECT id FROM life_signals WHERE being_id=? AND consumed_at IS NULL AND severity='urgent'",
            (being_id,),
        )}
    inbox_at_start = (last_message, prior_signals)
    rn_being_key = f"release_note:{being_id}"
    rn_seen_key = f"release_note_seen:{being_id}"
    resume = json.loads(running["resume_state"]) if running else {}
    creator_sent_voice = False
    compose: Callable[..., str] | None = None
    if running:
        episode_id, first_trigger = int(running["id"]), running["trigger"]
        system_prompt = running["system_prompt"]
        messages = json.loads(running["messages"] or "[]")
        steps = int(running["steps"] or 0)
        # Keep the original episode trigger for the journal. Routing can change
        # when a creator letter arrives during an autonomous waking.
        if not resume:
            resume = _upgrade_turn(store, memory, config, being, running, messages)
        if "local_calls" not in resume:
            # Older runners could commit an outbound row separately. Recover
            # only if there is no evidence of delivery for that episode.
            resume["local_calls"] = _legacy_letters(store, episode_id, messages)
        messages = _mark_interrupted_tools(messages, resume["local_calls"])
        if "sleep" not in resume:
            decision = _recorded_sleep(messages, config.default_sleep_hours)
            if decision:
                # The old format records wake start but no tool timestamp.
                start = datetime.fromisoformat(running["started_at"].replace("Z", "+00:00"))
                wake_at = start + timedelta(hours=decision["wake_in_hours"])
                resume.update(sleep=decision, wake_at=wake_at.isoformat(timespec="seconds"))
        trigger = resume.get("trigger", running["trigger"])
        creator_sent_voice = resume.get("voice", False)
        model_spec = being["model"]
        with store.tx() as c:
            if pending_trigger is not None and store.kv_get("paused", False):
                return {"ok": True, "skipped": "paused", "being_id": being_id}
            # Main used read_at alone. Restore only input still awaiting a
            # model response so a provider error can return it to the inbox.
            c.executemany("UPDATE messages SET read_episode_id=? WHERE id=? AND read_episode_id IS NULL",
                          [(episode_id, mid) for mid in resume.pop("legacy_reservations", [])])
            c.execute("UPDATE episodes SET messages=?, resume_state=? WHERE id=?",
                      (json.dumps(messages, ensure_ascii=False), json.dumps(resume), episode_id))
            c.execute(
                "UPDATE beings SET status = 'awake', last_wake_at = ?, wake_requested_at = ? WHERE id = ?",
                (now, _follow_up_wake(c, being_id, now), being_id),
            )
    else:
        # A first waking that was given up in the middle was hers all the same: she may have a name and have greeted everybody.
        if not state.get("birth_done") and not store.query_one(
                "SELECT 1 FROM episodes WHERE being_id = ? AND status = 'failed' AND steps > 0 LIMIT 1", (being_id,)):
            trigger = "birth"
        # Collect unread messages for this being
        unread = store.query(
            "SELECT m.*, b.name AS sender_name FROM messages m "
            "LEFT JOIN beings b ON b.id = m.sender_id "
            "WHERE m.recipient_type = 'being' AND m.recipient_id = ? AND m.read_at IS NULL "
            "ORDER BY m.id ASC LIMIT 20",
            (being_id,),
        )
        if trigger in ("schedule", "manual") and unread:
            # A first-turn retry is scheduled with provider backoff.
            senders = {m["sender_type"] for m in unread if m["requests_wake"]}
            if "creator" in senders:
                trigger = "creator"
            elif "peer" in senders:
                trigger = "peer"
        creator_sent_voice = any(m.get("channel") == "telegram_voice" for m in unread)
        pending_rels = store.query(
            "SELECT r.*, b.name AS from_name FROM relationships r "
            "JOIN beings b ON b.id = r.from_being_id "
            "WHERE r.to_being_id = ? AND r.status = 'proposed'",
            (being_id,),
        )
        positions = store.query(
            "SELECT * FROM positions WHERE being_id = ? ORDER BY updated_at DESC LIMIT 32",
            (being_id,),
        )
        mental_models = store.query(
            "SELECT * FROM mental_models WHERE being_id = ? ORDER BY updated_at DESC LIMIT 32",
            (being_id,),
        )
        other_beings = store.query(
            "SELECT id, name, kind, status FROM beings WHERE id != ? ORDER BY created_at ASC",
            (being_id,),
        )
        for bond in store.query("SELECT * FROM relationships WHERE ? IN (from_being_id, to_being_id) ORDER BY updated_at", (being_id,)):
            for other in other_beings:
                if other["id"] == bond["to_being_id"]:
                    answer = "it is not answered yet" if bond["status"] == "proposed" else f"the answer is: {bond['status']}"
                    other["bond"] = f"You proposed to be '{bond['proposed_kind']}', and {answer}."
                elif other["id"] == bond["from_being_id"]:
                    answer = "have not answered yet" if bond["status"] == "proposed" else f"have {bond['status']}"
                    other["bond"] = f"Has proposed to be '{bond['proposed_kind']}', and you {answer}."
        last_ep = store.query_one(
            "SELECT id, started_at, ended_at, status, steps, summary, mood, intention, messages FROM episodes "
            "WHERE being_id = ? AND (status = 'done' OR status = 'failed' AND steps > 0) AND trigger != 'dream' ORDER BY id DESC LIMIT 1",
            (being_id,),
        )
        if last_ep:
            last_ep["summary"] = _how_it_ended(store, being_id, last_ep)
            if last_ep["status"] == "failed":  # her plan was made before it and still holds
                last_ep["intention"] = state.get("intention")
        recent_mems = memory.recent_memories(being_id, limit=6)

        # Surface natural associative memories from unread letters & intention
        # Select the actual reason for waking before either the row or
        # character budget is applied. Other signals keep their queue order.
        if signal_id is None and monitors is not None:
            # After pause or restart a waiting creator letter can own the
            # trigger even though a briefing also requested the wake.
            requested = store.query_one(
                "SELECT id FROM life_signals WHERE being_id=? AND category IN ('briefing','life_checkin') "
                "AND severity='urgent' AND consumed_at IS NULL "
                "ORDER BY CASE category WHEN 'briefing' THEN 0 ELSE 1 END, id LIMIT 1", (being_id,),
            )
            signal_id = requested["id"] if requested else None
        pending_signals = monitors.unconsumed_signals(
            being_id, limit=12, priority_id=signal_id,
        ) if monitors is not None else []
        cues = [said_in(m["content"]) for m in unread]
        cues.extend(f"{s.get('title', '')} {s.get('summary', '')}" for s in pending_signals[:4])
        if state.get("intention"):
            cues.append(state["intention"])
        assoc_mems = memory.associate(being_id, cues, limit=3)

        # Match relevant procedural skills from room/skills/ (zero bloat if none match)
        relevant_skills: list[dict[str, Any]] = []
        try:
            from ..tools.skills import SkillManager

            ways = [way for way, sign in (("email", "[Email from "), ("voice message", "[Voice message]"), ("forwarded", "[Creator forwarded this message"))
                    if any(sign in m["content"] for m in unread)]  # a playbook can be made for them
            skill_query = "\n".join(cues + list(state.get("focus_threads") or []) + [trigger, *ways])
            relevant_skills = SkillManager(config.rooms_dir, being_id).find_relevant(skill_query, limit=3)
        except Exception:
            relevant_skills = []

        fed_peers = federation.list_peers() if (federation is not None and getattr(config, "federation_enabled", False)) else []
        system_prompt = build_system_prompt(
            being,
            positions=positions,
            other_beings=other_beings,
            mental_models=mental_models,
            server_mode=bool(getattr(config, "server_mode", False)),
            web_enabled=bool(getattr(config, "web_enabled", False)),
            life_partner_mode=config.life_partner_mode,
            federation_peers=fed_peers,
        )
        animals_glimpse = animals.wake_glimpse() if animals is not None else []
        last_creator_msg = store.query_one(
            "SELECT sender_type, created_at FROM messages "
            "WHERE (sender_type = 'creator' AND recipient_id = ?) "
            "   OR (sender_id = ? AND recipient_type = 'creator') "
            "ORDER BY id DESC LIMIT 1",
            (being_id, being_id),
        )
        rn_being = str(store.kv_get(rn_being_key, "") or "").strip()
        rn_all = str(store.kv_get("release_note:all", "") or "").strip()
        release_note_parts: list[str] = []
        if rn_being:
            release_note_parts.append(rn_being)
        if rn_all == str(store.kv_get(rn_seen_key, "") or ""):
            rn_all = ""
        if rn_all and trigger != "birth":
            release_note_parts.append(rn_all)
        release_note = "\n".join(release_note_parts)
        resume = {"trigger": trigger, "voice": creator_sent_voice, "note": rn_being, "global_note": rn_all, "at": now}
        if len(unread) == 1 and unread[0]["sender_type"] == "creator":
            related = TaskContinuityManager(store).related_task(being_id, unread[0]["content"])
            if related is not None:
                resume["related_task"] = str(related)

        unread_ids = {int(m["id"]) for m in unread}
        recent_rows = store.query(
            "SELECT id, sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, attachments, habit_eligible "
            "FROM messages "
            "WHERE ((sender_type = 'creator' AND recipient_type = 'being' AND recipient_id = ?) "
            "   OR  (sender_type = 'being' AND sender_id = ? AND recipient_type = 'creator')) "
            "AND (sender_type = 'being' OR read_at IS NOT NULL) "
            "ORDER BY id DESC LIMIT ?",
            (being_id, being_id, RECENT_CONVERSATION_LIMIT + len(unread_ids)),
        )
        recent_conversation = [
            r for r in reversed(recent_rows) if int(r["id"]) not in unread_ids
        ][-RECENT_CONVERSATION_LIMIT:]

        included_signal_ids: list[int] = []
        first_trigger = trigger

        event_context, due_events = ScheduledEventManager(store).wake_context(being_id, datetime.now(timezone.utc))
        if due_events and first_trigger in {"birth", "schedule"} and not unread:
            resume["scheduled_checks"] = due_events
        projects = state.get("ongoing_projects") if config.dream_hygiene_enabled else []
        project_context = ("## Ongoing projects\n" + "\n".join(f"- {p}" for p in projects[:8])) if projects else ""
        inspected = (_inspected_message_image_ids(store, being_id)
                     if any(_inbox_images(m) for m in recent_conversation) else set())
        last_end = _last_wake_end(store, being_id)

        def compose(
            letters: list[dict[str, Any]], signals: list[dict[str, Any]], shown: list[int], *, history: bool = True, memories: bool = True,
        ) -> str:
            plan = memories or not resume.get("without_plan", True)
            missing = "the memories that surfaced and your recent conversation" if memories else (
                f"your last waking, {'' if plan else 'your plan, '}your memories, your playbooks and your recent conversation")
            return build_wake_message(
                being=being if plan else dict(being, state=json.dumps({**state, "intention": ""})),
                plan_due=plan and plan_is_due(state, being["next_wake_at"], now),
                zone=config.get_timezone(),
                trigger=first_trigger,
                unread_messages=letters,
                pending_relationships=pending_rels if memories else [],
                recent_memories=recent_mems if memories else [],
                associative_memories=assoc_mems if history else [],
                last_episode=last_ep if memories else None,
                animals_glimpse=animals_glimpse,
                birth_wish=identity.get("birth_wish") or "",
                last_creator_msg=last_creator_msg,
                release_note=release_note,
                recent_conversation=recent_conversation if history else [],
                relevant_skills=relevant_skills if memories else [],
                life_signals=signals,
                included_signal_ids=shown,
                task_context="\n\n".join(filter(None, (
                    TaskContinuityManager(store).render_for_context(being_id), event_context, project_context,
                ))) if memories else "",
                last_wake_ended_at=last_end,
                inspected_images=inspected,
            ) + ("" if history else f"\n\n(Home) {REFUSED_WHOLE}, so this one is without {missing}. Nothing is lost: `recall` finds letters, notes and memories, "
                 "but the model may refuse that as well." + ("" if plan else " Your plan stays as it is if you name no other.")
                 + ("" if last_ep and REFUSED_WHOLE in str(last_ep["messages"]) else " Tell your creator about it."))  # once is enough

        wake_text = compose(unread, pending_signals, included_signal_ids)
        alerts_due = sum(s["severity"] == "urgent" and s["id"] in included_signal_ids for s in pending_signals)
        due = alerts_due + _questions(unread)
        if due > 1:  # she begins with several, see something_came()
            resume.update(more_due=due - 1, mixed=bool(alerts_due), alerts=bool(alerts_due))
        wake_images = _load_message_images(unread, config.home)
        first_msg: dict[str, Any] = {"role": "user", "text": wake_text}
        if wake_images:
            first_msg["images"] = wake_images
        messages = [first_msg]
        steps = 0
        candidates = _model_candidates(being, config, trigger)
        model_spec = candidates[0] if candidates else being["model"]

        habit_eligible = config.life_partner_mode and all(
            m["habit_eligible"] for m in unread + recent_conversation
        )
        with store.tx() as c:
            # Prompt assembly may take time. Commit ownership and the pause
            # check together, without interrupting an already active thought.
            if pending_trigger is not None and store.kv_get("paused", False):
                return {"ok": True, "skipped": "paused", "being_id": being_id}
            if included_signal_ids:
                # A rescan or settings change may have withdrawn a signal
                # while memories were being gathered. Do not send stale text.
                config.refresh()
                if monitors is not None:
                    monitors.dismiss_disabled_prompts()
                marks = ",".join("?" for _ in included_signal_ids)
                current = dict(c.execute(
                    f"SELECT id, summary FROM life_signals WHERE id IN ({marks}) AND consumed_at IS NULL "
                    "AND being_id=? AND episode_id IS NULL",
                    (*included_signal_ids, being_id),
                ))
                if any(current.get(s["id"]) != s["summary"] for s in pending_signals if s["id"] in included_signal_ids):
                    return {"ok": True, "skipped": "prompt_changed", "being_id": being_id}
            # A different process may have withdrawn the only request
            # before we even read the signal list. Recheck under the same
            # write lock as the new episode. Manual wakes and interrupted
            # episodes have their own reasons to proceed.
            if pending_trigger is not None:
                current_trigger = pending_trigger(being_id)
                if current_trigger is None:
                    return {"ok": True, "skipped": "not_due", "being_id": being_id}
                if trigger != "birth" and current_trigger != trigger:
                    return {"ok": True, "skipped": "trigger_changed", "being_id": being_id}
            cur = c.execute(
                "INSERT INTO episodes(being_id, trigger, status, started_at, model, system_prompt, messages, steps, habit_eligible, resume_state) "
                "VALUES (?, ?, 'running', ?, ?, ?, ?, 0, ?, ?)",
                (being_id, trigger, now, model_spec, system_prompt, json.dumps(messages, ensure_ascii=False),
                 int(habit_eligible), json.dumps(resume)),
            )
            episode_id = int(cur.lastrowid)
            if unread:
                ids = tuple(int(m["id"]) for m in unread)
                placeholders = ",".join("?" for _ in ids)
                c.execute(
                    f"UPDATE messages SET read_at=?, read_episode_id=? WHERE id IN ({placeholders})",
                    (now, episode_id, *ids),
                )
            # Reserve only the entries present in this persisted prompt. A restart
            # resumes the same episode, so the reservation survives a process exit.
            if included_signal_ids:
                c.executemany(
                    "UPDATE life_signals SET episode_id = ? WHERE id = ? AND being_id = ? AND consumed_at IS NULL",
                    [(episode_id, sid, being_id) for sid in included_signal_ids],
                )
            # Recheck inside the write transaction: messages and urgent signals
            # can arrive while we fetch memories or render the initial prompt.
            state["active_episode_id"] = episode_id
            c.execute(
                "UPDATE beings SET status = 'awake', last_wake_at = ?, wake_requested_at = ?, state = ? WHERE id = ?",
                (now, _follow_up_wake(c, being_id, now), json.dumps(state, ensure_ascii=False), being_id),
            )

    if on_event:
        on_event("episode_started", {"being_id": being_id, "episode_id": episode_id, "trigger": trigger, "model": model_spec})

    ctx = ToolContext(
        store=store,
        memory=memory,
        being_id=being_id,
        episode_id=episode_id,
        rooms_dir=config.rooms_dir,
        config=config,
        animals=animals,
        feeds=feeds,
        computer=computer,
        browser=browser,
        connectors=connectors,
        mcp=mcp,
        monitors=monitors,
        approvals=approvals,
        subagents=subagents,
        federation=federation,
        router=router,
        creator_sent_voice=creator_sent_voice,
        on_event=on_event,
        told_peers={tuple(one) for one in resume.get("told_peers", [])},
    )

    wrapup_notified = any(turn["role"] == "user" and "wrap-up steps left" in turn["text"] for turn in messages[1:])  # before an interruption
    candidates = _model_candidates(being, config, trigger)
    nudge_step = resume.get("offer_step")
    ctx.messaged_creator = resume.get("messaged", False)
    # She has planned this waking herself, for a plan or at an hour of her own. He may be waiting for it: "remind me in three hours".
    # Until a day that is far away she wakes up as usual, and nobody waits for that.
    planned = resume.get("plan_asked", False) or first_trigger == "schedule" and bool(state.get("intention") or state.get("alarm")) and (
        alarm_ahead(state) < (datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(timespec="seconds"))
    began = running["started_at"] if running else now
    plan_due = plan_is_due(state, being["next_wake_at"], began)

    def idle() -> bool:
        """She has neither called a tool nor written to him in this waking."""
        return not any(turn.get("tool_calls") for turn in messages) and not delivered_creator_messages(store, being_id, episode_id)

    def shown_now() -> bool:
        """Letters, alerts or her plan are waiting that count as read with her next reply."""
        return planned and not steps or bool(store.query_one(
            "SELECT 1 FROM messages WHERE read_episode_id = ? UNION ALL "
            "SELECT 1 FROM life_signals WHERE episode_id = ? AND consumed_at IS NULL LIMIT 1", (episode_id, episode_id)))

    def no_room(refusal: ProviderError) -> set[str]:
        """The models on Ollama that find the conversation too long. They are there, and take a shorter one."""
        return {spec for spec, error in refusal.failures if error and error.too_long
                and config.provider_settings(spec.partition(":")[0]).get("kind") == "ollama"}

    def only_too_long(refusal: ProviderError) -> bool:
        """Nobody objects to what is said, it is only too much. Then her plan can stay, as it is short."""
        objections = [error for _, error in refusal.failures if error and error.refused]
        return bool(objections) and all(error.too_long for error in objections)

    def shown_self(system: str) -> str:
        # Never strip the resident's identity (`# Your Self`), voice, values, or mental models.
        return system

    def turned_down_before() -> bool:
        """The same request has been turned down ten minutes ago."""
        if steps:
            return resume.get("broke_at") == steps
        before = store.query_one("SELECT status, summary FROM episodes WHERE being_id = ? AND id < ? ORDER BY id DESC LIMIT 1", (being_id, episode_id))
        return bool(before) and before["status"] == "failed" and "429" in before["summary"]

    def gentler(
        exc: ProviderError, ask: Callable[[list[dict[str, Any]]], tuple[Any, str]], system: str,
    ) -> tuple[Any, str, list[dict[str, Any]]]:
        """Bounded recovery when a model rejects oversized/image payloads — never strips identity or runs combinatorial API bisection."""
        refusal = exc

        def attempt(turns: list[dict[str, Any]]) -> tuple[Any, str, list[dict[str, Any]]] | None:
            nonlocal refusal
            log.warning("Episode #%s: %s. Retrying with lighter input.", episode_id, refusal)
            try:
                return *ask(turns), turns
            except ProviderError as again:
                if not again.refused:
                    raise
                refusal = again
                return None

        if exc.status == 429 and not turned_down_before():
            raise exc
        # 1. Strip images and offload giant pasted letters into room/ once (handles vision-unsupported / 413 / huge-log refusals).
        lighter = _lighter(store, config, being_id, episode_id, messages)
        if lighter is not None and (taken := attempt(lighter)):
            return taken

        def take_batch(
            letters: list[dict[str, Any]], signals: list[dict[str, Any]],
        ) -> tuple[Any, str, list[dict[str, Any]]] | None:
            # A rejected batch may still contain independent, time-sensitive
            # requests. Keep the same identity and the full text of each letter
            # we do show. Release the rest only with the first saved reply.
            shown: list[int] = []
            text = compose(letters, signals, shown, history=False, memories=False)
            if not letters and not shown and not plan_due:
                return None
            waiting = [m["id"] for m in unread if m not in letters]
            deferred = [sid for sid in included_signal_ids if sid not in shown]
            if waiting or deferred:
                text += "\n(Home) Other inputs are still waiting. Only act on what you can see."
            first: dict[str, Any] = {"role": "user", "text": text}
            if images := _load_message_images(letters, config.home):
                first["images"] = images
            if not (taken := attempt([first])):
                return None
            urgent = sum(s["severity"] == "urgent" and s["id"] in shown for s in signals)
            resume.update(letters_wait=bool(waiting or deferred), more_due=max(0, _questions(letters) + urgent - 1),
                          mixed=bool(urgent), alerts=bool(urgent), return_letters=waiting, return_signals=deferred)
            resume["voice"] = ctx.creator_sent_voice = any(m.get("channel") == "telegram_voice" for m in letters)
            return taken

        def rejected_batch() -> bool:
            return (not no_room(refusal) and not refusal.wants_no_tools and
                    (refusal.rejected_input or refusal.status in (400, 422) and not refusal.retryable))

        # Only split before any tool has run. Try the linked requests in
        # order first: a later letter may cancel an earlier one. Keep retries
        # bounded independently of queue size and retain all rejected inputs.
        if not steps and compose is not None and (unread or included_signal_ids or plan_due) and rejected_batch():
            signals = [s for s in pending_signals if s["id"] in included_signal_ids]
            urgent = [s for s in signals if s["severity"] == "urgent"]
            resume.update(without_habits=True, without_plan=False)
            batches = []
            if recent_conversation or last_ep or recent_mems or assoc_mems:
                batches.append((unread, signals, False))  # the old conversation alone can be rejected
            if state.get("intention") and (unread or signals):
                # If only the saved plan was refused, keep all current inputs
                # together. plan_unseen() preserves the plan for another wake.
                batches.append((unread, signals, True))
            if len(unread) > 1:
                batches.append((unread[1:], urgent, False))
                batches.append((unread[:-1], urgent, False))
                if len(unread) > 2:
                    # Try one interior omission, rotating it between wakes.
                    skip = 1 + episode_id % (len(unread) - 2)
                    batches.append((unread[:skip] + unread[skip + 1:], urgent, False))
            if urgent or plan_due:
                batches.append(([], urgent, False))
            if signals and unread:
                batches.append((unread, [], False))
            if signals and (len(signals) > 1 or not urgent):
                # Rotate on retries even when both queues have a blocked item.
                others = urgent if len(urgent) > 1 else signals
                batches.append(([], [others[episode_id % len(others)]], False))
            if len(unread) > 1:
                batches.append((unread[:1], [], False))
                batches.append(([unread[episode_id % len(unread)]], [], False))
            if urgent and plan_due:
                batches.append(([], [], False))
            tried = set()
            for letters, entries, omit_plan in batches:
                if not rejected_batch():
                    break
                key = (tuple(m["id"] for m in letters), tuple(s["id"] for s in entries), omit_plan)
                if key in tried:
                    continue
                tried.add(key)
                resume["without_plan"] = omit_plan
                if taken := take_batch(letters, entries):
                    return taken
            resume.pop("without_habits", None)
            resume.pop("without_plan", None)
        # 2. If a local Ollama model rejected the wake prompt for exceeding context length at step 0,
        # retry at most twice by trimming optional history, then optional memories/habits — never stripping `# Your Self` or letters.
        if not steps and compose is not None and no_room(refusal):
            fresh = unread
            signals = [s for s in pending_signals if s["id"] in included_signal_ids]

            def compact_turns(*, memories: bool) -> list[dict[str, Any]]:
                turns = [{"role": "user", "text": compose(fresh, signals, [], history=False, memories=memories)}]
                return _lighter(store, config, being_id, episode_id, turns) or turns

            if taken := attempt(compact_turns(memories=True)):
                return taken
            if no_room(refusal):
                resume.update(without_habits=True, without_plan=not only_too_long(refusal))
                if taken := attempt(compact_turns(memories=False)):
                    return taken
                if no_room(refusal) and alerts_due and unread:
                    resume["without_plan"] = False
                    if taken := take_batch([], [s for s in signals if s["severity"] == "urgent"]):
                        return taken
                resume.pop("without_habits", None)
                resume.pop("without_plan", None)
            # If a primary model that worked recently is only briefly unavailable, wait for it
            # rather than letting Ollama silently truncate the creator's letter.
            all_failures = [*(exc.failures or []), *(refusal.failures or [])]
            if no_room(refusal) and any(
                error is not None and not error.refused
                and _in_use(store, spec, 7 if spec in candidates[:1] else 2)
                for spec, error in all_failures
                if spec not in no_room(refusal)
            ):
                since = store.query_one(
                    "SELECT MIN(started_at) AS at FROM episodes WHERE being_id = ? AND id > "
                    "(SELECT COALESCE(MAX(id), 0) FROM episodes WHERE being_id = ? AND status = 'done' AND trigger != 'dream')",
                    (being_id, being_id),
                )["at"]
                waited = datetime.now(timezone.utc) - datetime.fromisoformat((since or utc_now()).replace("Z", "+00:00"))
                if waited < timedelta(hours=2):
                    refusal.waits = True
        raise refusal

    def something_came(by: str, number: int = 1) -> None:
        """Letters of the creator or alerts were put into the conversation, as if they had woken her. He waits for a word of hers again."""
        nonlocal trigger, nudge_step
        if trigger not in ANSWERED_TRIGGERS or ctx.messaged_creator:
            alert = by == "urgent_signal"
            resume.update(since=len(messages), more_due=number - 1, mixed=alert, alerts=alert)  # what she has written before was about something else
        else:  # something is still open, and her letter about one of them may be no answer to the other
            her_last = next(turn for turn in reversed(messages) if turn["role"] == "assistant")
            alerts = resume.get("alerts", False) or "urgent_signal" in (trigger, by)
            resume.update(more_due=resume.get("more_due", 0) + number, alerts=alerts, mixed=(
                resume.get("mixed", False) or alerts or not her_last.get("tool_calls")))  # she took this for her answer
        trigger = by if by == "creator" or trigger not in ANSWERED_TRIGGERS else trigger
        ctx.messaged_creator, nudge_step = False, None
        resume.update(trigger=trigger, messaged=False, settled=False, offer_step=None, sent_before=len(delivered_creator_messages(store, being_id, episode_id)))
        for asked in ("drop_asked", "nap_asked", "hours_asked"):  # what she decides now is something else
            resume.pop(asked, None)
        if before := resume.pop("asleep", None):  # her plan for the night did not know of it
            if before.get("done") or plan_still_due() or not (before.get("chosen") or before.get("asked")):
                resume["asleep_before"] = before  # it counts as soon as she goes to sleep: this waking can still be given up, with a plan that is due
            else:
                keep_promise(before)

    def letter_sent() -> None:
        nonlocal nudge_step
        if resume.get("more_due"):  # something is still open
            resume.update(more_due=resume["more_due"] - 1, settled=True)
            # Her earlier thoughts do not count if she was asked about them, or if all came from him, and she knew it when she wrote her letter.
            if nudge_step is not None or not resume["mixed"]:
                resume["since"] = len(messages)
            ctx.messaged_creator, nudge_step, resume["offer_step"] = False, None, None

    def plan_unseen() -> bool:
        """The model has refused her prompt with it."""
        return resume.get("without_plan", resume.get("without_habits", False))

    def plan_still_due() -> bool:
        """Its hour has come, and what she has decided for later has not taken its place yet."""
        return plan_due and not alarm_ahead(state, since=began)

    def hour_of(decision: dict[str, Any]) -> str:
        """That she would wake up at with this decision, or that her plan would wait for. One that an earlier build has saved has fewer fields."""
        hours = float(decision.get("wake_in_hours") or config.default_sleep_hours) + float(decision.get("later") or 0)
        return decision.get("hour") or (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")

    def hours_in(decision: dict[str, Any]) -> dict[str, Any]:
        """As she would name them now: the model can have been away for an hour since she has decided. Nothing, if she has named none."""
        if not decision.get("chosen"):
            return {"wake_in_hours": "", "wake_at": ""}
        left = datetime.fromisoformat(hour_of(decision)) - datetime.now(timezone.utc)
        return {"wake_in_hours": max(0.01, left.total_seconds() / 3600), "wake_at": decision.get("wake_at", "") if left > timedelta() else ""}  # not that of tomorrow

    def beside_plan(decision: dict[str, Any]) -> tuple[tuple[str, ...], frozenset[str], bool]:
        """The hour of her plan, the one of this decision and the present time in words, how the first can stand in a sentence, and whether the decision only
        says the plan again."""
        alarm, hour, said = alarm_ahead(state, since=began), hour_of(decision), decision.get("intention") or ""
        times = tuple(_wake_time(one, config.get_timezone()) for one in (alarm, hour, utc_now()))
        its = time_words(times[0], day=bool(alarm) and (not decision.get("chosen") or _apart(alarm, hour) < 10))
        return times, its, bool(said) and says_again(state.get("intention", ""), said, its | time_words(times[1]), times, bool(decision.get("on_the_clock")))

    def completed(arguments: dict[str, Any]) -> dict[str, Any]:
        """What her `sleep` means behind one that was put off. Where she says nothing now, what she has said there still holds."""
        if not (before := resume.get("asleep") or resume.get("asleep_before")):
            return arguments
        # Was she asked about the hour of her plan, or about something new beside it? An earlier build has saved that in another form.
        said, asked, plan = decide(arguments), before.get("asked") if "alone" in before else "", state.get("intention", "")
        silent, alone = not said["intention"] and not said["done"], before.get("alone") or {}
        if before.get("beside") and said["done"]:  # the plan that she was asked for, and not what she had named beside it
            return {**arguments, "intention": before["intention"], **(hours_in(before) if before.get("chosen") else {})}
        if asked == "new" and said["done"] and resume.get("asleep"):  # her plan is. What is new holds
            return {**arguments, "intention": alone["intention"], **hours_in({**before, "chosen": alone.get("chosen", bool(alone.get("wake_in_hours")))})}  # as an earlier build has saved it
        at = _wake_time(alarm_ahead(state, since=began), config.get_timezone())
        whole, its = said["intention"], time_words(at, day=True)
        # The same text once more, with her plan in it, but without the hours: so it was not meant for these alone.
        kept = (asked == "new" and whole == alone["intention"] and before.get("chosen") and not (before.get("on_the_clock") or said["chosen"] or said["unclear"])
                and not own_words(plan, whole, its))
        both = before["intention"] if silent or kept else ""
        if asked == "new" and whole and any(  # she names only what was missing, or what was quoted, maybe with its time
                fresh and fresh <= own_words(alone["intention"], whole) for fresh in (own_words(alone["intention"], one) for one in (plan, left_out(plan, alone["intention"], its)))):
            note = before["new"][len(alone["intention"]):]  # the home has written the new hour behind it. Her answer does not name that, but `at 15:00 and at 18:00` may
            both = f"{whole if own_words(plan, whole, its) else with_hour(plan if restates(plan, whole, its) else whole, at)} {left_out(alone['intention'], whole)}{note}"  # nothing twice
        if asked in ("new", "hour") and both:
            if asked == "hour" and said["on_the_clock"]:  # her answer
                return {**arguments, "intention": alone["intention"]}
            first = hour_of(before) if before.get("chosen") else alarm_ahead(state, since=began)
            if hour_of(said) > first if said["chosen"] else not said["unclear"]:  # both hold, with the first of the hours
                arguments = {**arguments, **hours_in(before)}
            return {**arguments, "intention": both}
        if asked == "gone" and silent and said["on_the_clock"] and (_apart(hour_of(said), hour_of(before)) > 10 or not before.get("on_the_clock")):
            return {**arguments, "intention": plan}  # she answers with the hour of her plan. Only if she says the same again, she drops it
        if asked == "new" and whole == alone["intention"] and before.get("on_the_clock") and not said["chosen"] and not said["unclear"]:
            return {**arguments, **hours_in({**before, "chosen": True})}  # the rest is gone, and so is its hour
        if asked == "hour" and said["intention"] and not said["chosen"] and not said["unclear"]:
            alarm, times = alarm_ahead(state, since=began), re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", said["intention"])  # `Remind him of the bank at 16:00.`
            near = lambda hour: next((time for time in times if _apart(decide({"wake_at": time})["hour"], hour) < 15), "")  # noqa: E731
            if (there := near(hour_of(before))) and (not alarm or not near(alarm) or hour_of(before) < alarm):  # with both times in it, it begins with the first
                return {**arguments, "wake_at": there}
        elif before.get("chosen") and not said["unclear"] and (
                not said["chosen"] or silent and before.get("intention") and before.get("on_the_clock") and not said["on_the_clock"]):  # hours can be a habit
            arguments = {**arguments, **hours_in(before)}
        if silent:
            arguments = {**arguments, "intention": before.get("intention") or "done" * bool(before.get("done"))}
        return arguments

    def keep_promise(decision: dict[str, Any]) -> None:
        """What she has decided in a `sleep` that was put off counts as if she had slept since."""
        hour, (times, its, _) = hour_of(decision), beside_plan(decision)
        alarm = alarm_holds(state, decision, hour, since=began, known=its | time_words(times[1]), times=times)
        plan = decision.get("intention") or (state.get("intention", "") if alarm else "")
        if not alarm and decision.get("chosen"):
            alarm = hour
            state["alarm_set_at"] = "" if decision.get("on_the_clock") else utc_now()
        state.update(intention=plan, alarm=alarm, plan_until={plan: alarm or hour} if plan else {})
        with store.tx() as c:
            c.execute("UPDATE beings SET state = json_set(state, '$.intention', ?, '$.alarm', ?, '$.alarm_set_at', ?, '$.plan_until', json(?)) WHERE id = ?",
                      (state["intention"], alarm, state.get("alarm_set_at", ""), json.dumps(state["plan_until"], ensure_ascii=False), being_id))

    def make_room(said: str) -> None:
        """She goes to sleep with another promise than the one that she has named before his last letter."""
        before = resume.get("asleep_before") or {}
        if said and before.get("intention") and before.get("chosen"):
            keep_promise(resume.pop("asleep_before"))

    def together(first: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        """Two calls of `sleep` in one reply, as by a model that takes it for a tool that sets one reminder. Both hold, with the first of the hours."""
        both = [first, said := decide(arguments)]
        one, other = (with_hour(call["intention"], _wake_time(hour_of(call), config.get_timezone())) if call["chosen"] else call["intention"] for call in both)
        if first["intention"] and said["intention"] and left_out(one, other):
            return {**arguments, "intention": f"{one} {other}", **hours_in(min(both, key=lambda call: (not call["chosen"], hour_of(call))))}
        if first["intention"] and not said["intention"] and not said["done"]:  # a plan keeps the hour that was named with it. The second call can only be the end of the day
            return {**arguments, "intention": first["intention"], **(hours_in(first) if first["chosen"] else {})}
        return {**arguments, **({"intention": "done"} if first["done"] and not said["intention"] else {}), **({} if said["chosen"] else hours_in(first))}

    def failed_call(turn: dict[str, Any]) -> bool:
        # Older episodes stored only the displayed text.
        return turn["failed"] if "failed" in turn else not_done(str(turn["content"]))

    def carried_out() -> bool:
        """She has done something since she was asked for her plan, and not only looked something up. An empty reply behind that is the end of it.

        If she had chosen only the hour, nobody waits for more than that."""
        calls: list[dict[str, Any]] = []
        for turn in messages[resume.get("plan_since", 0):]:
            if turn["role"] == "assistant":
                calls = list(turn.get("tool_calls") or [])
            elif turn["role"] == "tool" and calls:
                call, said = calls.pop(0), str(turn["content"])
                if not failed_call(turn) and not said.startswith("File not sent") and not (state.get("intention") and only_looks(call["name"], call["arguments"])):
                    return planned
        return False

    def unanswered_yet() -> bool:
        """She was shown something that counts as read with her next reply, or he may wait for a word of hers. An empty reply is no answer to that."""
        return shown_now() or (trigger in ANSWERED_TRIGGERS or planned and not carried_out()) and not ctx.messaged_creator

    def owed() -> bool:
        """So she is asked again, unless he has got a letter about a part of it, or the model has been asked often enough."""
        return shown_now() or unanswered_yet() and not resume.get("settled")

    def he_has_got() -> str:
        """Said whenever she is asked whether something was meant for him, so that she neither forgets a letter nor sends it twice."""
        sent = delivered_creator_messages(store, being_id, episode_id)
        return "Your creator has got " + (
            "from you in this waking: " + " / ".join(f'"{cut_short(text, 100)}"' for text in sent[-3:]) if sent else "nothing from you in this waking") + "."

    def unsent_text(index: int) -> bool:
        """She is about to sleep, but he waits for a word of hers, and something that she has written may have been meant for him.

        In a waking of her own only what stands beside a `sleep` can be, and only if she has a plan: each question costs a request with all that she has read."""
        calls = next((turn.get("tool_calls") or [] for turn in reversed(messages) if turn["role"] == "assistant"), [])
        sent = delivered_creator_messages(store, being_id, episode_id)[resume.get("sent_before", 0):]  # the same words can be meant for what came later
        thoughts = [turn for turn in messages[resume.get("since", 0):] if turn["role"] == "assistant" and str(turn.get("text") or "").strip()
                    and _letter_in(turn["text"]) not in sent and not any(call["name"] == "message_creator" for call in turn.get("tool_calls") or [])]
        promised = planned and bool(state.get("intention")) and any(call["name"] == "sleep" for turn in thoughts for call in turn.get("tool_calls") or [])
        return (bool(thoughts) and (trigger in ANSWERED_TRIGGERS or promised) and not ctx.messaged_creator and nudge_step is None and steps < max_steps
                and not any(call["name"] == "message_creator" for call in calls[index + 1:]))

    def left_undone() -> bool:
        """Another call of this reply has failed or was cut off, and she does not know it yet. After three times she may sleep all the same."""
        last = max(i for i, turn in enumerate(messages) if turn["role"] == "assistant")
        return steps < max_steps and resume.get("unsent", 0) < 3 and any(failed_call(turn) for turn in messages[last + 1:] if turn["role"] == "tool")

    def not_yet(decision: dict[str, Any]) -> None:
        """She learns first that something has failed."""
        resume.update(asleep=_in_doubt(decision), sleep=None, unsent=resume.get("unsent", 0) + 1)
        resume.pop("wake_at", None)
        ctx.sleep_requested = None

    def says_it_again(letter: str, *, voice: bool | None = None) -> bool:
        """Small models repeat themselves. But `Yes.` can be the answer to two questions of his, and he can want a letter as a voice note as well."""
        sent = store.query("SELECT content, want_voice FROM messages WHERE sender_id=? AND recipient_type='creator' AND episode_id=? ORDER BY id", (being_id, episode_id))
        return any(one["content"].strip() == letter and voice in (None, bool(one["want_voice"])) for one in sent[resume.get("sent_before", 0):]) and not (
            len(letter) < 40 and trigger == "creator" and not ctx.messaged_creator and not resume.get("alerts") and not resume.get("plan_asked"))

    def decide(arguments: dict[str, Any]) -> dict[str, Any]:
        return sleep_decision(arguments, config.default_sleep_hours, config.get_timezone(), began)

    task_mgr = TaskContinuityManager(store)
    # Persist attribution with each tool result, including across a process restart.
    def track_attempt(name: str, arguments: dict[str, Any], action: str, result: str, failed: bool) -> None:
        if name in {"background_task", "cli_agent"} and action == "start" and arguments.get("parent_task_id"):
            try:
                job = json.loads(result)
                parent = str(int(arguments["parent_task_id"]))
            except (TypeError, ValueError):
                return
            if isinstance(job, dict) and (job.get("ok") or job.get("status") in {"queued", "running", "done"}):
                resume.get("attempts", {}).pop(parent, None)
            return
        if name == "task_control":
            if action == "link_job":
                try:
                    link = json.loads(result)
                except ValueError:
                    return
                if link.get("ok"):
                    resume.get("attempts", {}).pop(str(link["task"]["id"]), None)
                return
            if action not in {"work", "start", "resume", "update", "complete", "wait_external", "cancel"}:
                return
            resume.pop("related_task", None)
            resume.pop("working_task", None)
            try:
                outcome = json.loads(result)
            except ValueError:
                return
            task = outcome.get("task") or {}
            if not outcome.get("ok") or not task:
                return
            key = str(task["id"])
            if task["status"] != "in_progress" or action == "resume":
                resume.get("attempts", {}).pop(key, None)
                return
            resume["working_task"] = key
            if action in ("work", "update"):
                attempt = resume.setdefault("attempts", {}).setdefault(key, {})
                if outcome.get("made_progress"):
                    attempt["progress"] = True
            return
        if name in {"sleep", "message_creator", "message_being"}:
            return
        key = resume.get("working_task")
        code = detect_infra_error(result) if failed else ""
        if not key and (code or resume.get("related_task") in resume.get("attempts", {})):
            key = resume.get("related_task")
        if not key:
            return
        attempt = resume.setdefault("attempts", {}).setdefault(key, {})
        if code:
            attempt["outage"] = [name, code]
            attempt["operation"] = _operation_id(name, arguments)
        elif not failed and attempt.get("operation") == _operation_id(name, arguments):
            attempt.pop("outage", None)
            attempt.pop("operation", None)

    def checkpoint_tool(
        index: int, call_id: str, name: str, arguments: dict[str, Any], *, recovering: bool = False,
    ) -> None:
        nonlocal nudge_step
        ctx.lookup_verified = None
        said_done, again = name == "sleep" and decide(arguments)["done"], name == "sleep" and resume.get("put_off") == steps
        if name == "sleep" and not again:
            said_done = said_done or bool(ctx.sleep_requested and ctx.sleep_requested["done"])
            make_room(decide(arguments)["intention"] or (resume.get("asleep") or {}).get("intention") or "")
            arguments = together(ctx.sleep_requested, arguments) if ctx.sleep_requested else completed(arguments)
        # Only local operations hold a transaction across execution.
        with store.tx() if name in ("message_creator", "task_control") else nullcontext():
            # A room path can now point at an earlier draft or a later edit.
            # Let the resident verify it before retrying an interrupted letter.
            letter = as_meant(name, arguments) if name == "message_creator" else {}
            attachment = file_named(letter)
            if again:  # twice in one reply. She has not read yet why the first one was put off
                result = "Sleep deferred: see the answer to your first call."
                if not said_done or not resume["first"]["intention"]:  # hours, and then that her plan is done
                    arguments, asleep = together(resume["first"], arguments), {} if said_done else resume.get("asleep") or {}
                    resume["asleep"] = {**decide(arguments), "summary": asleep.get("summary") or NO_ACCOUNT}
            elif attachment and recovering:
                result = "File not sent. Verify the current file after restart before sending."
            elif name == "sleep" and resume.get("attachment_pending"):
                resume["asleep"] = _in_doubt(decide(arguments))  # holds if she says no more
                result = "Sleep deferred. Your letter was not sent: see the error above. Send it again, or call `sleep` if it no longer matters."
            elif name == "sleep" and left_undone():
                not_yet(decide(arguments))
                result = ("Sleep deferred. Another call of this reply has failed or was cut off: see above. Find out what has become of it before you "
                          "repeat it, or call `sleep` if it no longer matters.")
            elif name == "sleep" and not resume.get("hours_asked") and steps < max_steps and (
                    problem := sleep_problem(decide(arguments), arguments, config.get_timezone())):
                resume.update(hours_asked=True, asleep=decide(arguments))  # once, and then the usual hours hold
                result = f"Sleep deferred. {problem} Then call `sleep` again."
            elif name == "sleep" and unsent_text(index):
                nudge_step = resume["offer_step"] = steps  # once: she may stay silent, but should do so on purpose
                resume["asleep"] = decide(arguments)
                result = (f"Sleep deferred. What you write without `message_creator` is not sent. {he_has_got()} "
                          "Call it if something was meant for them. Then call `sleep` again.")
            elif name == "message_creator" and not attachment and not recovering and says_it_again(
                    str(letter.get("text") or "").strip(), voice=_parse_bool(letter.get("voice"), default=ctx.creator_sent_voice)):
                result = "Delivered to your creator already: they have got this very letter in this waking, so it was not sent once more."
            elif name == "mcp" and str(arguments.get("action") or "").strip().lower() == "call" and any(
                    call["name"] == name and call["arguments"] == arguments for call in next(turn for turn in reversed(messages) if turn["role"] == "assistant")["tool_calls"][:index]):
                result = "This very call stands twice in your reply, and it was carried out once: see above."
            else:
                result = execute_tool(ctx, name, arguments)
                resume["told_peers"] = sorted(ctx.told_peers)
            # A log can start with "Error:" and a failed feed with its
            # title. Keep the actual read outcome until sleep is decided.
            # Listing cached output names or inspecting a past error is
            # not itself a failure, even though it proves no new claim.
            action = str(arguments.get("action") or "").strip().lower()
            measured = (name in ("room_file", "feeds") and action == "read"
                        or name == "connectors" and action != "propose_source"
                        or name == "room_file" and action == "view_page"
                        or name in ("recall", "read_note", "read_page", "browser", "run_shell", "view_message_image"))
            failed = not ctx.lookup_verified if measured and ctx.lookup_verified is not None else not_done(result)
            track_attempt(name, arguments, action, result, failed)
            if (name == "message_creator" and not result.startswith("Delivered to your creator")
                    and resume.get("unsent", 0) < 3):  # a model that repeats its mistake may sleep in the end
                if ctx.sleep_requested is not None:
                    resume["asleep"] = _in_doubt(ctx.sleep_requested)
                ctx.sleep_requested = None
                resume.update(sleep=None, attachment_pending=True, unsent=resume.get("unsent", 0) + 1)
                resume.pop("wake_at", None)
            elif name == "message_creator" and result.startswith("Delivered to your creator"):
                letter_sent()
            elif name != "sleep" and ctx.sleep_requested is not None and steps < max_steps and resume.get("unsent", 0) < 3 and failed:
                not_yet(ctx.sleep_requested)  # it came first in this reply, and she does not know yet that something else has failed
            resume["messaged"] = ctx.messaged_creator
            if name == "sleep" and result.startswith("Sleep deferred"):
                resume.update(put_off=steps, first=decide(arguments), sleep=None)
                resume.pop("wake_at", None)
                ctx.sleep_requested = None  # an earlier call of this reply. What it said is in the one that was put off
            if name == "sleep" and ctx.sleep_requested is not None:
                resume["sleep"] = ctx.sleep_requested
                resume["wake_at"] = (datetime.now(timezone.utc) + timedelta(
                    hours=ctx.sleep_requested["wake_in_hours"])).isoformat(timespec="seconds")
            if index in resume.get("local_calls", []):
                resume["local_calls"].remove(index)
            messages.append({"role": "tool", "tool_call_id": call_id, "tool_name": name, "content": result, "failed": failed})
            inline_done = list(ctx.inline_consumed_signals)
            ctx.inline_consumed_signals.clear()
            with store.tx() as c:
                c.execute(
                    "UPDATE episodes SET messages=?, resume_state=? WHERE id=?",
                    (json.dumps(messages, ensure_ascii=False), json.dumps(resume), episode_id),
                )
                if inline_done:
                    now_done = utc_now()
                    c.executemany(
                        "UPDATE life_signals SET consumed_at=?, episode_id=? "
                        "WHERE being_id=? AND dedup_key=? AND consumed_at IS NULL AND episode_id IS NULL",
                        [(now_done, episode_id, being_id, dkey) for dkey in inline_done],
                    )
        if on_event:
            on_event("tool_used", {"being_id": being_id, "episode_id": episode_id,
                                   "tool": name, "result_preview": result[:240]})

    try:
        soft_limit = max(2, int(config.max_steps_per_wake))
        wrapup_bonus = max(0, int(getattr(config, "wrapup_steps_per_wake", 10)))
        max_steps = soft_limit + wrapup_bonus
        ctx.sleep_requested = resume.get("sleep")
        if resume.get("local_calls"):
            batch = next(m["tool_calls"] for m in reversed(messages) if m["role"] == "assistant")
            for index in list(resume["local_calls"]):
                call = batch[index]
                if call["name"] not in _REPLAYABLE_TOOLS:
                    raise ValueError("Unexpected pending local tool")
                checkpoint_tool(index, call["id"], call["name"], call["arguments"], recovering=True)
        if resume.get("pending_letter"):
            _deliver_letter(ctx, resume)
        if running and ctx.sleep_requested is not None and left_undone():
            not_yet(ctx.sleep_requested)  # it came first in the reply that was cut off
            with store.tx() as c:
                c.execute("UPDATE episodes SET resume_state=? WHERE id=?", (json.dumps(resume), episode_id))
        # New mail still unread after a crash will request its own waking.
        sent_last = (ctx.messaged_creator and messages and messages[-1].get("role") == "assistant"
                     and not messages[-1].get("tool_calls"))
        if "at" not in resume:  # saved by an earlier build
            resume["at"] = running["started_at"] if not steps else resume.get("broke_since") if resume.get("broke_at") == steps else None
        unanswered = ""
        while steps < max_steps and ctx.sleep_requested is None and not sent_last:
            config.refresh()
            if resume["at"] and datetime.now(timezone.utc) - datetime.fromisoformat(resume["at"].replace("Z", "+00:00")) > timedelta(minutes=30):
                # The provider was away, the home was stopped, or the computer has slept: nothing else tells her.
                # Saved only together with the next reply, so that repeated attempts do not pile up notes.
                messages.append({"role": "user", "text": (
                    f"(Home) You were interrupted here for {_format_elapsed(resume['at'])}. "
                    f"It is {_wake_time(utc_now(), config.get_timezone())} now. Go on where you stopped.")})
            news = _drain_mid_episode_alerts(
                store, monitors, being_id, episode_id, config.get_timezone(), deferred=tuple(resume.get("return_signals", ())),
            ) if steps and nudge_step != steps and monitors is not None else []
            if news:  # Saved with the reply, too: until then an alert can still be withdrawn, and she must not go on with an old one.
                messages.append({"role": "user", "text": "\n".join([ALERTS_HEADER, *news])})
                something_came("urgent_signal", len(news))
            # Refresh current models in case user switched them live
            cur_being = store.query_one("SELECT model, background_model, fallback_model FROM beings WHERE id = ?", (being_id,))
            candidates = _model_candidates(cur_being or being, config, trigger)
            preferred = candidates[0] if candidates else model_spec

            # Keep the original identity, positions and memory snapshot.
            # Permissions and peer routing can change while a tool runs.
            _, marker, snapshot = system_prompt.partition("\n\n---\n# Your Self (")
            if marker:
                peers = federation.list_peers() if federation is not None and config.federation_enabled else []
                system = home_guidance(
                    server_mode=bool(config.server_mode), web_enabled=config.web_enabled,
                    life_partner_mode=config.life_partner_mode, federation_peers=peers,
                    has_housemates="\n## Other Beings in This Home" in snapshot, connectors_enabled=config.connectors_enabled,
                    computer_use=str(config.computer_use_mode).lower() != "off",
                ) + marker + snapshot
            else:
                system = system_prompt if config.life_partner_mode else system_prompt.replace(FORMER_LIFE_PARTNER_GUIDANCE, "", 1)
            # Never bake a mutable preference profile into a resumable conversation.
            habit_hint = ""
            if habits is not None:
                try:
                    habit_hint = habits.format_wake_hint(being_id).strip()
                except Exception:
                    log.debug("Habit hint unavailable", exc_info=True)

            def ask(turns: list[dict[str, Any]], *, max_tokens: int | None = None, models: list[str] | None = None) -> tuple[Any, str]:
                if habit_hint and turns and not resume.get("without_habits"):
                    wake = turns[0]["text"] + "\n\n## Creator Rhythm & Preferences\n" + habit_hint
                    turns = [dict(turns[0], text=wake), *turns[1:]]
                return router.complete_with_failover(
                    models or candidates, system=shown_self(system), messages=turns, tools=available_tools(config),
                    **({"max_tokens": max_tokens} if max_tokens else {}), **({"may_cut": True} if resume.get("may_cut") else {}),
                )

            try:
                reply, used_model = ask(messages)
            except ProviderError as exc:
                if not exc.refused:
                    raise
                try:
                    reply, used_model, taken = gentler(exc, ask, system)
                except ProviderError as refusal:
                    others = [spec for spec in candidates if spec not in no_room(refusal)]
                    if not no_room(refusal) or refusal.waits or steps and not others:
                        raise
                    if not steps:
                        # Even the shortest beginning does not fit into the window of this model. Ollama can leave out a part of it, so it may, for
                        # this waking. She gets all of it again.
                        resume["may_cut"] = True
                        for part in ("without_habits", "without_plan", "without_self"):
                            resume.pop(part, None)
                    try:
                        (reply, used_model), taken = ask(messages, models=others if steps else None), messages
                    except ProviderError as failure:
                        failure.failures = [*refusal.failures, *failure.failures]  # the first one is there, so she does not wait for ever
                        raise
                messages[:] = taken  # saved with the reply; checkpoint_tool shares this list
            # An empty reply is no decision to stay silent. Mostly a thought has used up all the tokens that a reply may have.
            for more in (1, 2):
                if reply.tool_calls or reply.text.strip() or not (_was_cut(reply) or _was_spoiled(reply) or owed()):
                    break
                cut = _was_cut(reply)
                hint = ("(Home) Your last reply reached its limit of length while you were still thinking, so nothing was said or done. Think briefly, then act."
                        if cut else "(Home) Your last reply was empty, so nothing was said or done. Call a tool, for example `sleep` if you want nothing more.")
                room = more * int(config.provider_settings(used_model.partition(":")[0]).get("max_tokens") or 4096) if cut and more > 1 else None
                try:
                    reply, used_model = ask([*messages, {"role": "user", "text": hint}], max_tokens=room)
                except ProviderError as exc:
                    if not exc.refused and exc.status != 408:
                        raise
                    break  # the server does not allow that many, or it takes too long to write them
            tried_key, unanswered = f"tried:{being_id}", ""
            silent = not reply.tool_calls and not reply.text.strip()
            if silent and unanswered_yet():
                unanswered = (f"No answer: {used_model} returned nothing, also when asked again"
                              + (" (it used up its tokens with thinking)." if _was_cut(reply) else "."))
            if silent and owed():
                # What she was shown counts as read with this reply. So it goes back into the queue, or the conversation goes on in ten minutes, but only
                # twice. A new letter and a new alert have attempts of their own.
                newest = [row["id"] for row in store.query(
                    "SELECT MAX(id) AS id FROM messages WHERE read_episode_id = ? UNION ALL "
                    "SELECT MAX(id) FROM life_signals WHERE episode_id = ? AND consumed_at IS NULL", (episode_id, episode_id))]
                tried, before = store.kv_get(tried_key) or (0, None)
                tried = tried + 1 if before == newest else 1
                store.kv_set(tried_key, [tried, newest] if tried < 3 else None)
                if tried < 3:
                    raise ProviderError(unanswered, retryable=True)
                resume["settled"] = True
            elif store.kv_get(tried_key):
                store.kv_set(tried_key, None)
            if used_model != preferred and on_event:
                on_event("model_failover", {
                    "being_id": being_id,
                    "episode_id": episode_id,
                    "from": preferred,
                    "to": used_model,
                })
            model_spec = used_model
            steps += 1

            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "text": reply.text,
                "thinking": reply.thinking,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": _scrub_web_tool_args(
                            tc.name,
                            tc.arguments,
                            secret=config.get_tavily_api_key() if hasattr(config, "get_tavily_api_key") else "",
                        ),
                        **({"signature": tc.signature} if tc.signature else {}),
                    }
                    for tc in reply.tool_calls
                ],
                "model": model_spec,
            }
            messages.append(assistant_msg)

            # These local operations commit atomically with the checkpoint.
            # Persist positions (IDs may repeat across turns). Never replay a
            # network tool, or infer non-delivery from a legacy missing result.
            resume.pop("attachment_pending", None)
            resume["at"] = utc_now()
            ctx.unconfirmed_writes.clear()
            resume["local_calls"] = [i for i, tc in enumerate(reply.tool_calls)
                                     if tc.name in _REPLAYABLE_TOOLS]
            # Persist immediately after model response (crash safety)
            with store.tx() as c:
                if steps == 1 and resume.get("letters_wait"):
                    c.executemany("UPDATE messages SET read_at=NULL, read_episode_id=NULL WHERE id=? AND read_episode_id=?",
                                  [(mid, episode_id) for mid in resume.get("return_letters", [])])
                    c.executemany("UPDATE life_signals SET episode_id=NULL WHERE id=? AND episode_id=? AND consumed_at IS NULL",
                                  [(sid, episode_id) for sid in resume.get("return_signals", [])])
                # read_episode_id is a temporary reservation. Save only durable
                # IDs of creator letters actually acknowledged by this reply.
                accepted = [r["id"] for r in c.execute(
                    "SELECT id FROM messages WHERE read_episode_id=? AND sender_type='creator' "
                    "AND recipient_id=? ORDER BY id", (episode_id, being_id),
                )]
                if accepted:
                    resume.setdefault("creator_letter_ids", []).extend(accepted)
                # Acknowledge only the inputs the provider has now seen.
                c.execute("UPDATE messages SET read_episode_id=NULL WHERE read_episode_id=?", (episode_id,))
                alerts = [row["id"] for row in c.execute("SELECT id FROM life_signals WHERE episode_id=? AND consumed_at IS NULL", (episode_id,))]
                if alerts:
                    c.executemany("UPDATE life_signals SET consumed_at=? WHERE id=?", [(utc_now(), signal_id) for signal_id in alerts])
                    if monitors is not None:
                        monitors.acknowledge_calendar(being_id, alerts)
                if steps == 1 and resume.get("return_signals") and monitors is not None:
                    monitors.apply_deferred_scans(being_id)
                elif alerts:
                    c.execute("DELETE FROM kv WHERE key=?", (f"deferred_scan:{being_id}",))
                if steps == 1:
                    # The saved reply acknowledges the original live prompt.
                    # Only acknowledge notes actually shown, preserving concurrent edits.
                    note = resume.pop("note", "")
                    global_note = resume.pop("global_note", "")
                    if note and str(store.kv_get(rn_being_key, "") or "").strip() == note:
                        store.kv_set(rn_being_key, "")
                    if global_note and str(store.kv_get("release_note:all", "") or "").strip() == global_note:
                        store.kv_set(rn_seen_key, global_note)

                # Save the exact opt-in before trying delivery. A failed
                # write must not force another model call to recreate it.
                offered = any(turn["role"] == "user" and turn["text"].startswith("(Home)") and "`/message_creator `" in turn["text"]
                              or turn["role"] == "tool" and str(turn["content"]).startswith("Sleep deferred. What you write") for turn in messages[1:])
                letter = _letter_in(reply.text) if offered and not any(call.name == "message_creator" for call in reply.tool_calls) else ""
                if letter and not says_it_again(letter):
                    if _was_cut(reply) and not reply.tool_calls and resume.get("unsent", 0) < 2:  # its end is missing
                        resume["unsent"] = resume.get("unsent", 0) + 1
                        nudge_step = resume["offer_step"] = steps
                        messages.append({"role": "user", "text": (
                            "(Home) Your letter was not sent: it reached the limit of length, so its end is missing. "
                            "Send a shorter one, again beginning with `/message_creator `.")})
                    else:
                        resume["pending_letter"] = letter
                c.execute(
                    "UPDATE episodes SET messages=?, steps=?, model=?, resume_state=?, "
                    "habit_eligible=habit_eligible AND ? WHERE id=?",
                    (json.dumps(messages, ensure_ascii=False), steps, model_spec, json.dumps(resume),
                     int(config.life_partner_mode), episode_id),
                )

            sent_as_text = bool(resume.get("pending_letter"))
            if sent_as_text:
                _deliver_letter(ctx, resume)
                letter_sent()
                resume["messaged"] = ctx.messaged_creator
            if on_event and (reply.text or reply.thinking):
                on_event("being_thought", {
                    "being_id": being_id,
                    "episode_id": episode_id,
                    "step": steps,
                    "text": reply.text,
                    "thinking": reply.thinking,
                })

            if reply.tool_calls:
                for index, tc in enumerate(reply.tool_calls):
                    checkpoint_tool(index, tc.id, tc.name, tc.arguments)
                if ctx.pending_images:
                    messages.append({
                        "role": "user",
                        "text": VISUAL_OBSERVATION,
                        "images": list(ctx.pending_images),
                    })
                    ctx.pending_images.clear()
                    with store.tx() as c:
                        c.execute(
                            "UPDATE episodes SET messages = ? WHERE id = ?",
                            (json.dumps(messages, ensure_ascii=False), episode_id),
                        )
                if ctx.sleep_requested is not None:
                    break

            # Persist the injected prompt together with its inbox reservation.
            # A crash can now resume that exact turn, and a provider failure
            # restores only the newly injected mail, never completed actions.
            if steps < max_steps and not resume.get("letters_wait") and not more_letters_expected():  # she reads an album when all of it has come
                with store.tx() as c:
                    new_rows, new_imgs, new_voice = _drain_mid_episode_messages(store, being_id, episode_id)
                    if new_rows:
                        active_id = resume.get("working_task")
                        label = f"Task #{active_id}" if active_id and all(
                            row["sender_type"] == "creator" for row in new_rows
                        ) else ""
                        inj_msg: dict[str, Any] = {"role": "user", "text": _format_mid_episode_inbox(
                            new_rows, config.get_timezone(), context_label=label,
                        )}
                        if new_imgs:
                            inj_msg["images"] = new_imgs
                        messages.append(inj_msg)
                        if number := _questions(new_rows):
                            something_came("creator", number)
                            resume["voice"] = ctx.creator_sent_voice = ctx.creator_sent_voice or new_voice
                        c.execute(
                            "UPDATE episodes SET messages=?, resume_state=? WHERE id=?",
                            (json.dumps(messages, ensure_ascii=False), json.dumps(resume), episode_id),
                        )
                if new_rows:
                    if on_event:
                        on_event("mid_episode_message_received", {
                            "being_id": being_id,
                            "episode_id": episode_id,
                            "count": len(new_rows),
                            "message_ids": [int(r["id"]) for r in new_rows],
                        })
                    if not reply.tool_calls:
                        continue

            if reply.tool_calls:
                if wrapup_bonus > 0 and not wrapup_notified and steps >= soft_limit and steps < max_steps:
                    wrapup_notified = True
                    messages.append({
                        "role": "user",
                        "text": (
                            f"(Home) You have reached {soft_limit} steps in this waking. "
                            f"You have +{max_steps - steps} wrap-up steps left to write notes, save memories or files, "
                            "message anyone if you wish, and call `sleep` when ready."
                        ),
                    })
                    with store.tx() as c:
                        c.execute(
                            "UPDATE episodes SET messages = ? WHERE id = ?",
                            (json.dumps(messages, ensure_ascii=False), episode_id),
                        )
                continue

            if messages[-1]["role"] == "user" and steps < max_steps:
                continue  # the home has just said something that she has not read yet
            # What she has planned may be to remind him. And a model that cannot call tools has no other way to write, also if nobody waits for it.
            if (trigger in ANSWERED_TRIGGERS or planned or reply.without_tools) and not ctx.messaged_creator and nudge_step is None and steps < max_steps:
                if not sent_as_text:  # once: she may stay silent, but should do so on purpose
                    nudge_step = resume["offer_step"] = steps
                messages.append({"role": "user", "text": (
                    "(Home) " + ("Your letter was delivered. " if sent_as_text else "" if silent else "Your previous text was not sent. It stays in your journal as an inner thought. ")
                    + f"{he_has_got()} If there is something for them that they have not got, call `message_creator`. If tool calls are unavailable, "
                    "you may instead start your next reply with `/message_creator ` followed only by the letter you want to send. "
                    "If you prefer to stay silent, call `sleep` or say so.")})
                with store.tx() as c:
                    c.execute(
                        "UPDATE episodes SET messages=?, resume_state=? WHERE id=?",
                        (json.dumps(messages, ensure_ascii=False), json.dumps(resume), episode_id),
                    )
                continue
            if not silent and not sent_as_text and (_was_cut(reply) or _was_spoiled(reply)) and resume.get("broke_off", 0) < 2 and steps < max_steps:
                resume["broke_off"] = resume.get("broke_off", 0) + 1  # this is no decision to end the waking either
                messages.append({"role": "user", "text": (
                    "(Home) Your last reply broke off after these words, so what you wanted to do then was not done. "
                    "Go on with a shorter one, or call `sleep` if you want nothing more.")})
                with store.tx() as c:
                    c.execute(
                        "UPDATE episodes SET messages=?, resume_state=? WHERE id=?",
                        (json.dumps(messages, ensure_ascii=False), json.dumps(resume), episode_id),
                    )
                continue
            break

        # Finalize episode
        make_room((not ctx.sleep_requested and resume.get("asleep") or {}).get("intention") or "")
        before = resume.get("asleep_before") or {}
        sleep_info = dict(ctx.sleep_requested or resume.get("asleep") or (before if before.get("intention") or before.get("chosen") else {}))
        if not ctx.sleep_requested and sleep_info.get("chosen"):  # as many hours as are left of them
            sleep_info.update({name: value for name, value in decide(hours_in(sleep_info)).items() if name in ("wake_in_hours", "later", "hour")})
        sent_texts = delivered_creator_messages(store, being_id, episode_id)
        # Journal text stays available for DREAM and the journal view only.
        fallback_text = " / ".join(sent_texts[-2:])[:280]
        if unanswered and fallback_text:
            unanswered = f"{fallback_text} (Then {unanswered.removeprefix('No answer: ')})"
        summary = unanswered or sleep_info.get("summary") or fallback_text or QUIET
        mood = sleep_info.get("mood") or state.get("mood") or "calm"
        wake_hours = float(sleep_info.get("wake_in_hours") or config.default_sleep_hours)
        ended = utc_now()
        next_wake = resume.get("wake_at") or (datetime.now(timezone.utc) + timedelta(hours=wake_hours)).isoformat(timespec="seconds")
        # The hour that she has named. The timer has lost the fraction of its last second.
        hour = (datetime.fromisoformat(next_wake) + timedelta(hours=float(sleep_info.get("later") or 0), microseconds=999_000)).isoformat(timespec="seconds")

        # Reload state in case tools modified identity/state
        latest = store.query_one("SELECT state FROM beings WHERE id = ?", (being_id,))
        latest_state = json.loads(latest["state"]) if latest else state
        # The hour that she has chosen herself holds if another waking came before it, for example a letter. If it has come during this one, she
        # is woken at once.
        times = tuple(_wake_time(one, config.get_timezone()) for one in (latest_state.get("alarm") or "", hour, utc_now()))
        alarm = alarm_holds(latest_state, sleep_info, hour, since=min(began, ended), known=time_words(*times[:2]), times=times)  # the clock can have been set right meanwhile
        # Her plan holds until its hour, and then ends with the first waking in which she has done anything, whatever has woken her: a model can
        # return nothing or only words. It also ends whenever she goes to sleep without a new one, unless she could not see it.
        # If no model has a word for it, she tries again for half a day.
        plan, half_a_day = latest_state.get("intention", ""), (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat(timespec="seconds")
        first_silence = (latest_state.get("silent_since") or {}).get(plan) or ended
        gave_up = bool(unanswered) and not carried_out() and first_silence > half_a_day
        still_open = gave_up or not sleep_info and (not plan_due or idle())
        intention = sleep_info.get("intention") or ""
        keep_unseen = bool(plan) and plan_unseen() and not sleep_info.get("done") and not intention
        if keep_unseen:
            # A nap chosen without seeing the existing reminder can end
            # earlier, but must not silently move it past its promised time.
            alarm = alarm_ahead(latest_state, since=min(began, ended))
        if alarm:  # until an hour that is more than three days away she wakes up as usual
            near = alarm < (datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(timespec="seconds")
            next_wake = min(alarm, next_wake) if sleep_info.get("chosen") or not near else alarm
            hour, still_open = alarm, True
        elif sleep_info.get("chosen"):
            alarm, still_open = hour, gave_up
            latest_state["alarm_set_at"] = "" if sleep_info.get("on_the_clock") else ended  # hours are counted from a clock that can be wrong
        kept = {}
        # An answer to a simultaneous request is not an explicit decision
        # about a timed plan. Carry it once, without bouncing sleep or changing
        # a chosen wake time. Never resurrect a cancelled or replaced plan.
        collision = bool(plan and plan_due and state.get("alarm") and not planned
                         and first_trigger in ANSWERED_TRIGGERS and not sleep_info.get("done")
                         and not intention and not latest_state.get("review_due_plan"))
        latest_state.pop("review_due_plan", None)
        if collision:
            latest_state["review_due_plan"] = True
            if not sleep_info.get("chosen"):
                next_wake = min(next_wake, (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(timespec="seconds"))
        if not intention and (still_open or keep_unseen or collision):
            intention, kept = plan, latest_state.get("plan_until") or {}
        latest_state["mood"] = mood
        latest_state["intention"] = intention
        latest_state["plan_until"] = {intention: kept.get(intention) or hour} if intention else {}
        latest_state["silent_since"] = {plan: first_silence} if gave_up and plan_due and intention == plan else {}
        latest_state["alarm"] = alarm
        latest_state["active_episode_id"] = None
        latest_state["birth_done"] = True

        with store.tx() as c:
            # A reduced step limit can prevent processing an already reserved
            # batch. Return only that unseen batch, never acknowledged inputs.
            c.execute("UPDATE messages SET read_at=NULL, read_episode_id=NULL WHERE read_episode_id=?", (episode_id,))
            c.execute("UPDATE life_signals SET episode_id=NULL WHERE episode_id=? AND consumed_at IS NULL", (episode_id,))
            # A request can both arrive and be withdrawn during a live
            # thought. Reconcile under the same lock as the sleep decision.
            # Only the rejected inputs need backoff. Unseen backlog outside
            # this prompt and concurrent arrivals still request a fresh wake.
            deferred = (max(resume.get("return_letters") or [0]), set(resume.get("return_signals", ())))
            follow_up = _follow_up_wake(c, being_id, ended, backoff_after=deferred if resume.get("letters_wait") else None)
            if resume.get("letters_wait"):  # they are tried again in ten minutes, as after a failure
                next_wake = min(next_wake, (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds"))
            next_wake = ScheduledEventManager(store).finish_wake(
                being_id, next_wake, resume.get("scheduled_checks", {}), datetime.now(timezone.utc),
            )
            # The media folder has the pictures of the letters. Every daily backup would hold another copy.
            for turn in messages:
                turn.pop("images", None)
            c.execute(
                "UPDATE episodes SET status = 'done', ended_at = ?, summary = ?, mood = ?, intention = ?, steps = ?, messages = ? WHERE id = ?",
                (ended, summary, mood, intention, steps, json.dumps(messages, ensure_ascii=False), episode_id),
            )
            c.execute("DELETE FROM kv WHERE key=?", (f"signal_retry:{being_id}",))
            c.execute(
                "UPDATE beings SET status = 'sleeping', next_wake_at = ?, wake_requested_at = ?, state = ? WHERE id = ?",
                (next_wake, follow_up, json.dumps(latest_state, ensure_ascii=False), being_id),
            )

            for task_id, attempt in resume.get("attempts", {}).items():
                task_mgr.record_episode_outcome(
                    being_id, int(task_id), made_progress=bool(attempt.get("progress")),
                    infra_block=attempt.get("outage"),
                )

    except Exception as exc:
        # She must not stay marked awake. If saving that fails too, World.wake_being takes over,
        # and also if the conversation is to be resumed after the rest that it gives her.
        away = _who_is_away(store, router, candidates, shown_self(system_prompt), available_tools(config), exc) if steps else ""
        goes_on = _goes_on_later(store, episode_id, resume, exc, away=away)
        if goes_on and not isinstance(exc, ProviderError):
            raise
        if isinstance(exc, ProviderError):
            error, summary = str(exc), f"Provider error: {exc}"
        else:
            log.exception("Episode #%s of %s failed", episode_id, being_id)
            error = redact_all_secrets(f"{type(exc).__name__}: {exc}")
            summary = f"Unexpected error: {error}"
        ended = utc_now()
        retry_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
        # An unrelated failed turn must not borrow the next ten minutes
        # past her own alarm. An expired alarm still needs normal backoff.
        if alarm := alarm_ahead(state, since=ended):
            retry_at = min(retry_at, alarm)
        if goes_on:  # the episode stays open, with everything she has read
            with store.tx() as c:
                c.execute("UPDATE episodes SET summary = ? WHERE id = ?", (f"Interrupted, goes on later. {summary}"[:1000], episode_id))
                c.execute(
                    "UPDATE beings SET status = 'sleeping', next_wake_at = ?, wake_requested_at = ? WHERE id = ?",
                    (retry_at, _follow_up_wake(c, being_id, ended, backoff_after=inbox_at_start), being_id),
                )
                # An alert that she has not read yet waits outside, where it can be withdrawn or completed. It wakes her in ten minutes at the earliest.
                c.execute("UPDATE life_signals SET episode_id = NULL WHERE episode_id = ? AND consumed_at IS NULL", (episode_id,))
                if monitors is not None:
                    monitors.apply_deferred_scans(being_id)
            store.log_event("episode_interrupted", {"episode_id": episode_id, "error": error}, being_id=being_id)
            if on_event:
                on_event("episode_failed", {"being_id": being_id, "episode_id": episode_id, "error": error})
            return {"ok": False, "episode_id": episode_id, "being_id": being_id, "error": error}
        with store.tx() as c:
            # The media folder has the pictures. A prompt that is given up needs no copy of them.
            given_up = json.loads(c.execute("SELECT messages FROM episodes WHERE id = ?", (episode_id,)).fetchone()["messages"])
            for turn in given_up:
                turn.pop("images", None)
            c.execute(  # and during an outage every resident would leave a copy of her system prompt every ten minutes
                "UPDATE episodes SET status = 'failed', ended_at = ?, summary = ?, messages = ?, "
                "system_prompt = CASE WHEN steps THEN system_prompt ELSE '' END WHERE id = ?",
                (ended, summary, json.dumps(given_up, ensure_ascii=False), episode_id),
            )
            # Preserve arrivals that were not in the prompt without letting
            # restored inbox rows bypass provider backoff. The episode link
            # survives a restart and does not overwrite the sending episode.
            follow_up = _follow_up_wake(c, being_id, ended, backoff_after=inbox_at_start)
            c.execute(
                "UPDATE messages SET read_at=NULL, read_episode_id=NULL WHERE read_episode_id=?",
                (episode_id,),
            )
            # A failed first response to an urgent alert borrows the wake
            # timer. Keep the resident's own schedule across retries/restarts.
            retry_key = f"signal_retry:{being_id}"
            prior = store.kv_get(retry_key, {})
            scheduled = being["next_wake_at"]
            if scheduled == prior.get("retry_at"):
                scheduled = prior.get("scheduled")
            if c.execute(
                "SELECT 1 FROM life_signals WHERE episode_id=? AND consumed_at IS NULL AND severity='urgent'",
                (episode_id,),
            ).fetchone() and (scheduled is None or scheduled > now):
                store.kv_set(retry_key, {"scheduled": scheduled, "retry_at": retry_at})
            else:
                c.execute("DELETE FROM kv WHERE key=?", (retry_key,))
            c.execute(
                "UPDATE life_signals SET episode_id = NULL WHERE being_id = ? AND episode_id = ? AND consumed_at IS NULL",
                (being_id, episode_id),
            )
            # Keep changes made by tools on earlier successful turns.
            state = json.loads(c.execute("SELECT state FROM beings WHERE id=?", (being_id,)).fetchone()["state"])
            state["active_episode_id"] = None
            c.execute(
                "UPDATE beings SET status = 'sleeping', next_wake_at = ?, wake_requested_at = ?, state = ? WHERE id = ?",
                (retry_at, follow_up, json.dumps(state, ensure_ascii=False), being_id),
            )
            if monitors is not None:
                monitors.apply_deferred_scans(being_id)
        store.log_event("episode_failed", {"episode_id": episode_id, "error": error}, being_id=being_id)
        if on_event:
            on_event("episode_failed", {"being_id": being_id, "episode_id": episode_id, "error": error})
        return {"ok": False, "episode_id": episode_id, "being_id": being_id, "error": error}

    # The waking is saved as done; from here on an error cannot turn it into a failed one.
    store.log_event(
        "episode_done",
        {"episode_id": episode_id, "steps": steps, "mood": mood, "next_wake_at": next_wake},
        being_id=being_id,
    )
    if on_event:
        on_event("episode_done", {
            "being_id": being_id,
            "episode_id": episode_id,
            "steps": steps,
            "summary": summary,
            "mood": mood,
            "next_wake_at": next_wake,
        })
    return {
        "ok": True,
        "episode_id": episode_id,
        "being_id": being_id,
        "steps": steps,
        "summary": summary,
        "mood": mood,
        "next_wake_at": next_wake,
        "messaged_creator": ctx.messaged_creator,
    }
