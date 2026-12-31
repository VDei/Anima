"""Sleep consolidation ('Dreaming'): distills older episodes into autobiographical memory."""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import re
import time
from typing import Any, Callable

from ..config import Config
from ..core.being import one_key
from ..core.charter import _wake_time, delivered_creator_messages
from ..core.habits import HabitTracker, _same, _says_nothing, confidence_in, cut_short, texts_in
from ..providers.base import ProviderError
from ..providers.router import ModelRouter
from ..store import Store, parse_row_id, utc_now
from .lint import format_lint_report, lint_memory_graph
from .recall import _LATER, MemoryEngine, Question, _tokenize_hybrid

log = logging.getLogger("anima.dream")


def _waiting(store: Store, being_id: str, *, after: int = 0) -> int:
    row = store.query_one(
        "SELECT COUNT(*) AS n FROM episodes WHERE being_id = ? AND status = 'done' "
        "AND consolidated = 0 AND trigger != 'dream' AND id > ?",
        (being_id, after),
    )
    return int(row["n"]) if row else 0


DEFAULT_DREAM_COOLDOWN_S = 1800.0


def _dream_in_cooldown(store: Store, being_id: str, *, now_ts: float | None = None) -> bool:
    raw = store.kv_get(f"dream_cooldown_until:{being_id}", 0.0)
    try:
        until = float(raw or 0.0)
    except (TypeError, ValueError):
        return False
    now = time.time() if now_ts is None else float(now_ts)
    return until > now


def _set_dream_cooldown(
    store: Store,
    being_id: str,
    seconds: float = DEFAULT_DREAM_COOLDOWN_S,
    *,
    now_ts: float | None = None,
) -> None:
    now = time.time() if now_ts is None else float(now_ts)
    store.kv_set(f"dream_cooldown_until:{being_id}", now + max(1.0, float(seconds)))


def _parse_supersede_links(raw: Any) -> list[tuple[int, int]]:
    """Parse validated `(old_id, new_id)` memory supersession pairs from dream JSON."""
    out: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    if not isinstance(raw, list):
        return out
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        old_id = parse_row_id(item.get("old_id"))
        new_id = parse_row_id(item.get("new_id"))
        if old_id and new_id and old_id != new_id and (old_id, new_id) not in seen:
            seen.add((old_id, new_id))
            out.append((old_id, new_id))
    return out


def _apply_supersede_link(conn: Any, being_id: str, old_id: int, new_id: int) -> bool:
    """Apply one validated supersede link inside an active SQLite write transaction."""
    if not parse_row_id(old_id) or not parse_row_id(new_id):
        return False
    # A distinct live target with no outgoing edge cannot lead back to the source.
    return conn.execute(
        "UPDATE memories SET superseded_by = ? WHERE id = ? AND being_id = ? "
        "AND archived = 0 AND superseded_by IS NULL AND id != ? AND EXISTS ("
        "SELECT 1 FROM memories WHERE id = ? AND being_id = ? AND archived = 0 AND superseded_by IS NULL)",
        (new_id, old_id, being_id, new_id, new_id, being_id),
    ).rowcount == 1


def _correction_candidates(store: Store, being_id: str, report: dict) -> dict[tuple[int, int], dict]:
    """Offer only complete, similarly attributed memory pairs identified by the local linter."""
    offered = {}
    for pair in report.get("duplicate_memories", [])[:8]:
        old, new = pair["older_id"], pair["newer_id"]
        row = store.query_one(
            "SELECT a.content AS old_text, b.content AS new_text FROM memories a JOIN memories b "
            "ON a.being_id=b.being_id AND a.authority=b.authority AND a.speaker=b.speaker AND a.source=b.source "
            "WHERE a.being_id=? AND a.id=? AND b.id=? AND a.archived=0 AND b.archived=0 "
            "AND a.superseded_by IS NULL AND b.superseded_by IS NULL "
            "AND length(a.content)<=400 AND length(b.content)<=400",
            (being_id, old, new),
        )
        if row:
            offered[old, new] = {"old_id": old, "new_id": new, **row}
        if len(offered) >= 3:
            break
    return offered


def _merge_ongoing_projects(
    existing: Any,
    incoming: Any,
    *,
    max_items: int = 8,
    max_chars: int = 200,
) -> list[str]:
    """Durably merge ongoing project threads without dropping active items on partial dream updates."""
    out: list[str] = []
    seen: set[str] = set()
    # A partial update may reorder known projects. New additions use free slots only.
    active = {re.sub(r"\s+", " ", raw).strip()[:max_chars].casefold()
              for raw in (existing if isinstance(existing, list) else []) if isinstance(raw, str) and raw.strip()}
    for source in (incoming, existing):
        if not isinstance(source, list):
            continue
        for raw in source:
            if not isinstance(raw, str):
                continue
            val = re.sub(r"\s+", " ", raw).strip()[:max_chars]
            if not val:
                continue
            key = val.casefold()
            if key in seen or (key not in active and len(active | seen) >= max_items):
                continue
            seen.add(key)
            out.append(val)
            if len(out) >= max_items:
                return out
    return out


def should_dream(
    store: Store,
    being_id: str,
    *,
    threshold: int = 5,
    respect_cooldown: bool = False,
    now_ts: float | None = None,
) -> bool:
    """Whether enough wakings wait for a dream. If the last one has failed, only those since then count, or it would fail after each waking."""
    if respect_cooldown and _dream_in_cooldown(store, being_id, now_ts=now_ts):
        return False
    return _waiting(store, being_id, after=store.kv_get(f"dream_failed:{being_id}", 0)) >= max(1, threshold)


_DREAM_KEYS = frozenset({"insights", "focus_threads", "mental_models", "creator_profile", "voice_anchor"})
_HYGIENE_KEYS = frozenset({"ongoing_projects", "completed_projects", "supersede_links"})


def _extract_dream(text: str, keys: frozenset[str] = _DREAM_KEYS) -> dict[str, Any] | None:
    """The last JSON object with a dream in a reply. Thoughts and drafts can stand before it. None if it was cut off."""
    found, last, at = None, set(), 0
    while (at := text.find("{", at)) >= 0:
        try:
            value, end = json.JSONDecoder(strict=False).raw_decode(text, at)
        except (ValueError, RecursionError):
            if (key := re.match(r'\{\s*"(\w+)"', text[at:at + 200])) and key[1] in keys:
                found = None
            at += 1
            continue
        if parts := value.keys() & keys:  # some write an object for each part, or for each mental model. What was there before one that begins anew was a draft, or the form
            goes_on = found and (not parts & found.keys() or len(parts) == 1 and parts == last)
            if goes_on and parts == last == {"mental_models"}:
                value = {**value, "mental_models": [one for each in (found, value) for one in _models_in(each["mental_models"])]}
            found, last, at = {**found, **value} if goes_on else value, parts, end
        else:
            at += 1
    return found


def _read_dream(said: str, *, hygiene: bool = False) -> dict[str, Any] | None:
    """Small models also write a comma too many, or a dictionary of Python with single quotes."""
    keys = _DREAM_KEYS | _HYGIENE_KEYS if hygiene else _DREAM_KEYS
    dream = _extract_dream(said, keys) or _extract_dream(re.sub(r",(?=\s*[]}])", "", said), keys)
    if not dream and (start := [m.start() for m in re.finditer(r"\{\s*'(\w+)'\s*:", said) if m[1] in keys]):
        with contextlib.suppress(ValueError, SyntaxError, MemoryError, RecursionError):
            dream = ast.literal_eval(said[start[-1]:said.rindex("}") + 1])
    return dream


# As earlier builds have written it. Some homes have these words in the profile.
_EARLIER_FORM = ('"optional observed daily/weekly habits" "optional communication or life preferences" "optional ongoing life priorities/projects" '
                 '"optional tentative hypotheses to verify gently"')


def _without_the_form(value: Any, form: str) -> Any:
    """Small models leave the words of the form where they have nothing to say. `optional observed daily/weekly habits` stood in each prompt as a habit of his."""
    if isinstance(value, dict):
        return {key: _without_the_form(one, form) for key, one in value.items()}
    if isinstance(value, list):
        kept = [one for one in (_without_the_form(one, form) for one in value) if one is not None]
        return kept if kept or not value else None  # an empty list ends what stood there before
    return None if isinstance(value, str) and len(value) > 20 and f'"{value.strip()}"' in form else value


def _has_words(value: Any) -> bool:
    if isinstance(value, (dict, list)):
        return any(map(_has_words, value.values() if isinstance(value, dict) else value))
    return isinstance(value, str) and bool(value.strip())


def _anew(subject: str, before: str, now: str) -> bool:
    """Whether a summary was written anew, so that it holds a good part of what stood there. Otherwise it is only what is new, or says in some way that nothing is.
    Of a correction or of another language only the model can say so, with `replaces`."""
    named, whole = Question(subject), before.split(_LATER)[0]
    held, new = ({part for part, n in _tokenize_hybrid(text, lambda word: not named.word_for(word)).items() if n} for text in (whole, now))
    return 3 * len(held & new) >= len(held) or len(whole) > 800 and 3 * len(held & new) >= len(new)  # that of an earlier build can be too long to be said again


def _of_the_same(before: str, now: str) -> bool:
    """Whether two summaries speak of the same. Роман is a man, and роман a novel, and one word that both have can be the name of the creator."""
    about = Question(before)
    return len({word for *_, word in about.forms_in(now)}) >= min(2, len(about.words))


def _models_in(value: Any) -> list[Any]:
    """A list of mental models. Small models also write one without the list, all of them under their subjects, or a list for each kind."""
    if not isinstance(value, dict) or {"subject", "summary"} & value.keys():
        return value if isinstance(value, list) else [value]
    kinds = [item if isinstance(item, list) and any(isinstance(one, dict) for one in item)
             else [{"subject": name, **(item if isinstance(item, dict) else {"summary": item})}] for name, item in value.items()]
    return [one for kind in kinds for one in kind]


def consolidate_sleep(
    store: Store,
    memory: MemoryEngine,
    router: ModelRouter,
    being_row: dict[str, Any],
    *,
    max_episodes: int = 8,
    life_partner_mode: bool = True,
    on_consolidated: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run a quiet sleep-consolidation pass for a being.

    Distills unconsolidated episodes into lasting autobiographical memories,
    updates her active focus threads, and keeps future wake contexts lean.
    """
    being_id = being_row["id"]
    cfg = getattr(router, "config", None)
    zone = cfg.get_timezone() if isinstance(cfg, Config) else None
    # So many wakings can only wait if dreams have failed for long, maybe because of one of them. Take a few at a time, without
    # anything else that the model could object to, and give up on those with which it fails again. Go on like this until few are left.
    failed = f"dream_failed:{being_id}"
    enough = 2 * max(max_episodes, int(cfg.dream_every_episodes) if isinstance(cfg, Config) else 0)
    stuck = bool(store.kv_get(failed)) and _waiting(store, being_id) >= enough
    episodes = store.query(
        "SELECT id, trigger, started_at, ended_at, summary, mood, intention, messages, habit_eligible "
        "FROM episodes WHERE being_id = ? AND status = 'done' AND consolidated = 0 AND trigger != 'dream' "
        "ORDER BY id ASC LIMIT ?",
        (being_id, 3 if stuck else max_episodes),
    )
    if not episodes:
        if on_consolidated:
            with store.tx():
                on_consolidated()
        return {"consolidated": 0, "insights": [], "focus_threads": []}

    # DREAM still consolidates autobiographical memories. Do not infer a
    # creator profile from a digest that includes opted-out conversation.
    life_partner_mode = life_partner_mode and not stuck and all(ep["habit_eligible"] for ep in episodes)
    identity = json.loads(being_row["identity"])
    state = json.loads(being_row["state"])

    digest_parts: list[str] = []
    ep_ids: list[int] = []
    for ep in episodes:
        ep_ids.append(int(ep["id"]))
        excerpt = str(ep.get("summary") or "").strip()
        try:
            ep_msgs = json.loads(ep.get("messages") or "[]")
            if not isinstance(ep_msgs, list):
                ep_msgs = []
        except Exception:
            ep_msgs = []
        sent_texts = delivered_creator_messages(store, being_id, int(ep["id"]))
        if not excerpt or excerpt == "Quiet waking.":
            bits = [m.get("text", "") for m in ep_msgs if isinstance(m, dict) and m.get("role") == "assistant" and m.get("text")]
            if bits:
                excerpt = " / ".join(b[:240] for b in bits[-2:])
            elif sent_texts:
                excerpt = " / ".join(t[:600] for t in sent_texts[-2:])
        extra_replies = [t for t in sent_texts if t not in excerpt]
        replies_line = ""
        if extra_replies:
            joined = " / ".join(extra_replies[-2:])
            if len(joined) > 600:
                joined = joined[:597].rstrip() + "…"
            replies_line = f"\nWhat I wrote to my creator: {joined}"
        digest_parts.append(
            f"Episode #{ep['id']} ({ep['trigger']}, {_wake_time(ep['started_at'], zone)}, mood={ep.get('mood') or '-'}):\n"
            f"Summary: {excerpt or '(quiet waking)'}{replies_line}\n"
            f"Intention left: {ep.get('intention') or '-'}"
        )

    digest = "\n\n".join(digest_parts)
    # First those to which nights have added what they had not seen, so that they do not grow for ever. Then those of whom the wakings speak.
    existing_models = [] if stuck else sorted(store.query(
        "SELECT subject, summary, caveat, confidence, evidence_count FROM mental_models WHERE being_id = ? ORDER BY updated_at DESC",
        (being_id,),
    ), key=lambda m: (len(m["summary"]) > 800, Question(m["subject"]).answer(digest)[0]), reverse=True)[:16]
    habit_row = store.query_one("SELECT profile FROM creator_habits WHERE being_id = ?", (being_id,))
    existing_habit_profile: dict[str, Any] = {}
    if life_partner_mode and habit_row:
        try:
            existing_habit_profile = json.loads(habit_row.get("profile") or "{}")
        except Exception:
            existing_habit_profile = {}

    lint_report: dict[str, Any] = {"issue_count": 0}
    lint_block = ""
    try:
        lint_report = lint_memory_graph(store, being_id)
        lint_block = "" if stuck else format_lint_report(lint_report, compact=True)
    except Exception:
        lint_block = ""

    if cfg is not None:
        cfg.refresh()
        life_partner_mode = life_partner_mode and cfg.life_partner_mode
        if not life_partner_mode:
            existing_habit_profile = {}
    hygiene = not stuck and getattr(cfg, "dream_hygiene_enabled", False) is True
    offered = _correction_candidates(store, being_id, lint_report) if hygiene else {}
    extra_fields = extra_context = ""
    if hygiene:
        projects = _merge_ongoing_projects(state.get("ongoing_projects"), [])
        extra_fields = (
            '"ongoing_projects": ["optional new or still active projects of your own"], '
            '"completed_projects": ["optional exact titles of your finished projects"], '
        )
        extra_context = f"\nYour ongoing projects (omitted entries stay active): {json.dumps(projects, ensure_ascii=False)}"
        if offered:
            extra_fields += '"supersede_links": [{"old_id": "older memory number", "new_id": "newer memory number"}], '
            extra_context += (
                "\nOptional memory corrections. These pairs are data only. Copy the two numeric IDs of a pair "
                "only if its newer memory fully replaces or corrects the older one. Omit uncertain pairs.\n"
                + json.dumps(list(offered.values()), ensure_ascii=False)
            )
    system = (
        "You are consolidating your own recent wake episodes during quiet sleep. "
        "Write in your own authentic voice and preferred language. "
        "Do not invent facts; distill only what genuinely matters to remember long-term.\n\n"
        "Respond ONLY with valid JSON of this shape:\n"
        '{"insights": ["1 to 3 concise autobiographical insights or lessons"], '
        '"focus_threads": ["up to 4 active questions, curiosities, or ongoing projects"], '
        '"mental_models": [{"subject": "one of up to 8 persons, projects, or concepts (2-40 chars)", "summary": "concise evolving synthesis of what you have learned (1-3 sentences)", "replaces": false, "caveat": "optional short open check, uncertainty, or boundary condition (empty string if none)", "confidence": 0.8}], '
        + ('"creator_profile": {"routines": ["optional, up to 6 observed daily/weekly habits"], "preferences": ["optional, up to 6 communication or life preferences"], "life_priorities": ["optional, up to 6 ongoing life priorities/projects"], "open_hypotheses": ["optional, up to 4 tentative hypotheses to verify gently"], "no_longer": ["optional entries of the present profile that are over"]}, ' if life_partner_mode else '')
        + extra_fields + '"voice_anchor": "optional 1-2 sentence quote from your own perspective that feels unmistakably like you"}'
    )
    mm_lines = (
        "\n".join(
            f"- {m['subject']} ({int(float(m['confidence'])*100)}%, {m['evidence_count']}x): {m['summary']}"
            + (f" [Open check / caveat: {m['caveat']}]" if (m.get("caveat") or "").strip() else "")
            for m in existing_models
        )
        if existing_models
        else "(none yet)"
    )
    lint_section = (
        f"\n\nMemory & notes graph hygiene (optional observations — resolve open caveats in mental_models "
        f"or add a cleanup thread only if genuinely worthwhile):\n{lint_block}"
        if lint_block
        else ""
    )
    habit_section = (
        f"\nCurrent creator life & habit profile (dialectical — refine, or omit if unchanged. A list that you write takes the place of the one here, so write all of it that still holds): "
        f"{json.dumps(existing_habit_profile, ensure_ascii=False)}"
        if existing_habit_profile
        else ""
    )
    user_msg = (
        f"Who I am right now: {identity.get('name', being_row['name'])} — {'' if stuck else identity.get('narrative', '')}\n"
        f"Previous focus threads: {json.dumps([] if stuck else state.get('focus_threads') or [], ensure_ascii=False)}\n"
        "Current mental models (refine if new episodes deepened or changed them; omit unchanged ones. A summary that only adds something is put behind the one here. "
        f"If yours says all that still holds, set `replaces` to true, and it takes its place. That is how something wrong, over, or to be forgotten goes away):\n{mm_lines}"
        f"{habit_section}"
        f"{lint_section}{extra_context}\n\n"
        f"Recent episodes to consolidate:\n\n{digest}"
    )

    roles = store.query_one(
        "SELECT model, background_model, fallback_model FROM beings WHERE id=?", (being_id,),
    ) or being_row
    candidates = [
        m for m in dict.fromkeys([
            str(roles.get("background_model") or "").strip(),
            str(roles.get("model") or "").strip(),
            str(roles.get("fallback_model") or "").strip(),
        ]) if m
    ]

    def give_up() -> None:
        with store.tx() as c:
            c.executemany("UPDATE episodes SET consolidated = 1 WHERE id = ?", [(ep_id,) for ep_id in ep_ids])
            # A web retry must not retire another batch after a lost reply.
            if on_consolidated:
                on_consolidated()

    store.kv_set(failed, store.query_one("SELECT MAX(id) AS id FROM episodes WHERE being_id = ?", (being_id,))["id"])  # until it has succeeded
    try:
        reply, used_model = router.complete_with_failover(
            candidates,
            system=system,
            messages=[{"role": "user", "text": user_msg}],
            tools=[],
            temperature=0.5,
            may_cut=True,
        )
    except ProviderError as exc:
        # One of the models objects to these wakings, and no other takes them. While they are only away, the wakings wait.
        if stuck and exc.rejected_input and all(error and error.rejected_input for _, error in exc.failures):
            give_up()
        raise

    said = reply.text if reply.text.strip() else reply.thinking or ""
    dream = _read_dream(said, hygiene=hygiene)
    parsed = _without_the_form(dream, system + _EARLIER_FORM)
    if parsed != dream and not _has_words(parsed):  # nothing but the form. The wakings wait, as after an answer that nobody can read
        parsed = None
    insights: list[str] = []
    focus_threads: list[str] = list(state.get("focus_threads") or [])
    mental_models_in: list[dict[str, Any]] = []
    creator_profile_in: dict[str, Any] = {}
    voice_anchor = ""

    if parsed:
        insights = [text for text in texts_in(parsed.get("insights")) if not _says_nothing(text)][:3]
        raw_threads = parsed.get("focus_threads")
        if (told := [text for text in texts_in(raw_threads) if not _says_nothing(text)]) or raw_threads == []:
            unseen = focus_threads if stuck else []  # three of them stay. If only such dreams work, there must be room for something new
            told += [] if isinstance(raw_threads, list) else focus_threads  # one text is no new list
            focus_threads = [*dict.fromkeys([*unseen[:3], *told, *unseen[3:]])][:5]
        for item in _models_in(parsed.get("mental_models"))[:8]:
            if isinstance(item, dict):
                subj = str(item.get("subject") or "").strip()[:80]
                summ = cut_short(" ".join(texts_in(item.get("summary"))).replace(_LATER, "; later: "), 800)
                caveat = cut_short(" ".join(texts_in(item.get("caveat"))), 240)
                caveat = None if item.get("caveat") is None or _says_nothing(caveat) else caveat  # not mentioned, and so not answered either
                known = next((f"{m['subject']} {m['summary']}" for m in existing_models if one_key(m["subject"]) == one_key(subj)), "")
                if subj and summ and not _says_nothing(summ, known):
                    mental_models_in.append({"subject": subj, "summary": summ, "caveat": caveat, "confidence": confidence_in(item.get("confidence"), -1),
                                             "replaces": str(item.get("replaces")).strip().lower() == "true"})
        profile = parsed.get("creator_profile")
        for part in profile if isinstance(profile, list) else [profile]:
            creator_profile_in.update(part if isinstance(part, dict) else {})
        voice_anchor = cut_short(" ".join(text for text in texts_in(parsed.get("voice_anchor")) if not _says_nothing(text)), 320)
    else:  # cut off, refused, or only thoughts. A memory is for ever, so none of this may become one, and the wakings wait.
        log.warning("The dream of %s could not be read, so her last wakings leave no memory yet: %s did not write the JSON that it was asked for. "
                    "If this happens again, choose another background model.", being_row["name"], used_model)
        if stuck and not reply.alternative_unavailable:
            give_up()
        return {"consolidated": 0, "insights": [], "focus_threads": focus_threads, "mental_models": [],
                "skipped": "unreadable_reply" if reply.text.strip() else "empty_reply"}

    now = utc_now()
    with store.tx() as c:  # all or nothing: from wakings that count as consolidated she learns nothing more
        # Settings can change while the provider is consolidating a dream.
        if cfg is not None:
            cfg.refresh()
        if life_partner_mode and creator_profile_in and cfg is not None and cfg.life_partner_mode:
            # A failed profile write may already have rolled back the
            # transaction. Never mark the source episodes complete after it.
            HabitTracker(store, cfg).update_dialectical_profile(being_id, creator_profile_in)

        store.kv_set(failed, int(stuck))
        ep_cur = c.execute(
            "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, consolidated) "
            "VALUES (?, 'dream', 'done', ?, ?, ?, ?, ?, 1, ?, 1)",
            (
                being_id,
                now,
                now,
                used_model,
                system,
                json.dumps([
                    {"role": "user", "text": user_msg},
                    {"role": "assistant", "text": reply.text, "thinking": reply.thinking},
                ], ensure_ascii=False),
                f"Consolidated {len(ep_ids)} episodes into {len(insights)} insights.",
            ),
        )
        dream_ep_id = int(ep_cur.lastrowid)

        placeholders = ",".join("?" for _ in ep_ids)
        c.execute(f"UPDATE episodes SET consolidated = 1 WHERE id IN ({placeholders})", tuple(ep_ids))

        # They can have been changed since the dream began, for example by a clock that was set right.
        being = c.execute("SELECT identity, state FROM beings WHERE id = ?", (being_id,)).fetchone()
        identity, state = json.loads(being["identity"]), json.loads(being["state"])
        state["focus_threads"] = focus_threads
        state["last_dream_at"] = now
        if hygiene and cfg.dream_hygiene_enabled:
            _set_dream_cooldown(store, being_id)
            finished = {p.casefold() for p in _merge_ongoing_projects([], parsed.get("completed_projects")) if p in projects}
            current = _merge_ongoing_projects(state.get("ongoing_projects"), [])
            active = [p for p in current if p.casefold() not in finished]
            incoming = _merge_ongoing_projects([], parsed.get("ongoing_projects"))
            state["ongoing_projects"] = _merge_ongoing_projects(active, [p for p in incoming if p.casefold() not in finished])
            for old, new in _parse_supersede_links(parsed.get("supersede_links")):
                if (old, new) in offered:
                    _apply_supersede_link(c, being_id, old, new)
        if voice_anchor:
            anchors = list(identity.get("voice_anchors") or [])
            if voice_anchor not in anchors:
                anchors.append(voice_anchor)
                identity["voice_anchors"] = anchors[-4:]
                c.execute(
                    "UPDATE beings SET identity = ? WHERE id = ?",
                    (json.dumps(identity, ensure_ascii=False), being_id),
                )
                c.execute(
                    "INSERT INTO identity_history(being_id, episode_id, section, identity_snapshot, created_at) VALUES (?, ?, 'voice_anchor', ?, ?)",
                    (being_id, dream_ep_id, json.dumps(identity, ensure_ascii=False), now),
                )
        c.execute(
            "UPDATE beings SET state = ? WHERE id = ?",
            (json.dumps(state, ensure_ascii=False), being_id),
        )
        for mm in mental_models_in:
            known = c.execute("SELECT subject, summary, caveat, confidence FROM mental_models WHERE being_id = ? ORDER BY updated_at DESC", (being_id,)).fetchall()
            old = next((m for m in known if m["subject"] == mm["subject"]), None) or next(
                (m for m in known if one_key(m["subject"]) == one_key(mm["subject"]) and _of_the_same(m["summary"], mm["summary"])), None)
            mm["subject"] = old["subject"] if old else mm["subject"]
            # What the dream has not seen it cannot have refined. And who only copies the beginning takes nothing back that came later. But who says all of it once
            # more can have settled the open question.
            if old and (mm["subject"] not in {m["subject"] for m in existing_models}
                        or not (mm["replaces"] or _same(mm["summary"], old["summary"]))
                        and (mm["summary"] in old["summary"] or not _anew(mm["subject"], old["summary"], mm["summary"]))):
                whole, *later = old["summary"].split(_LATER)
                later = [*(one for one in later if one != mm["summary"]), *([mm["summary"]] if later or mm["summary"] not in whole else [])]
                while len(later) > 1 and len(_LATER.join([whole, *later])) > 800:  # so much of it stands in her prompt
                    del later[0]
                mm.update(summary=_LATER.join([whole, *later]), caveat=mm["caveat"] or old["caveat"])
            if mm["caveat"] is None:  # not mentioned, and so it stays
                mm["caveat"] = old["caveat"] if old else ""
            if mm["confidence"] < 0:
                mm["confidence"] = old["confidence"] if old else 0.7
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at, episode_id) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(being_id, subject) DO UPDATE SET "
                "  summary = excluded.summary, "
                "  caveat = excluded.caveat, "
                "  confidence = excluded.confidence, "
                "  evidence_count = mental_models.evidence_count + 1, "
                "  updated_at = excluded.updated_at, "
                "  episode_id = excluded.episode_id",
                (being_id, mm["subject"], mm["summary"], mm.get("caveat", ""), mm["confidence"], now, now, dream_ep_id),
            )
        for ins in insights:
            if c.execute("SELECT 1 FROM memories WHERE being_id = ? AND content = ? AND superseded_by IS NULL LIMIT 1", (being_id, ins)).fetchone():
                continue  # she has learned it before
            memory.add_memory(being_id, ins, kind="dream", importance=4, tags=["dream", "consolidation"], episode_id=dream_ep_id,
                              created_at=episodes[-1]["ended_at"] or now)  # `tomorrow` was said then. The nights before can have failed for weeks

        if on_consolidated:
            on_consolidated()

    store.log_event(
        "dream_consolidated",
        {
            "episodes": ep_ids,
            "insights_count": len(insights),
            "mental_models_count": len(mental_models_in),
            "lint_issues": int(lint_report.get("issue_count") or 0),
        },
        being_id=being_id,
    )
    return {
        "consolidated": len(ep_ids),
        "dream_episode_id": dream_ep_id,
        "insights": insights,
        "focus_threads": focus_threads,
        "mental_models": mental_models_in,
        "lint_issues": int(lint_report.get("issue_count") or 0),
    }
