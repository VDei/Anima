"""Structured owner task continuity, external waits, infra block guard, and standing guidance.

Provides an opt-in, zero-migration persistence layer (stored in existing `kv` rows)
so long-running tasks survive wake boundaries without burning retry budgets on:
- waiting for external replies (`waiting_external`) with scoped relevance matching,
- transient tool/infrastructure failures (`infra_paused`),
- active linked `background_tasks` rows,
- standing working guidance that should never expire like a finite task.

When a home has no tasks and no standing guidance, `render_for_context()` returns `""`
and wake prompts are unchanged.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..store import Store, utc_now

ACTIVE_TASK_STATUSES = frozenset({"in_progress", "waiting_external", "infra_paused", "awaiting_review"})
TERMINAL_TASK_STATUSES = frozenset({"completed", "cancelled"})
VALID_TASK_STATUSES = ACTIVE_TASK_STATUSES | TERMINAL_TASK_STATUSES | frozenset({"blocked"})

DEFAULT_MAX_CONTINUATIONS = 5
MAX_TASKS_STORED = 200
MAX_GUIDANCE_ITEMS = 50
MAX_LIST_ITEMS = 20
MAX_TITLE_CHARS = 180
MAX_SPEC_CHARS = 2000
MAX_ITEM_CHARS = 240
MAX_GUIDANCE_CHARS = 600

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WORD_RE = re.compile(r"[\w]{3,}", re.UNICODE)

# Transient infrastructure/service failure signatures that should pause a task
# cleanly instead of burning its productive continuation budget.
_INFRA_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gateway_timeout", re.compile(r"\b(?:http(?:\s+error)?\s*504\b|gateway[_\s-]+timeout)", re.IGNORECASE)),
    ("bad_gateway", re.compile(r"\b(?:http(?:\s+error)?\s*502\b|bad[_\s-]+gateway)", re.IGNORECASE)),
    ("service_unavailable", re.compile(r"\b(?:http(?:\s+error)?\s*503\b|service[_\s-]+unavailable|temporarily[_\s-]+unavailable)", re.IGNORECASE)),
    ("connection_refused", re.compile(r"\b(?:connection[_\s-]+refused|econnrefused)\b", re.IGNORECASE)),
    ("connection_reset", re.compile(r"\b(?:connection[_\s-]+reset|econnreset|broken[_\s-]+pipe|remotedisconnected)\b", re.IGNORECASE)),
    ("worker_down", re.compile(r"\b(?:worker[_\s-]+(?:down|unavailable|offline)|backend[_\s-]+unavailable)\b", re.IGNORECASE)),
    ("unreachable", re.compile(r"\b(?:host[_\s-]+unreachable|network[_\s-]+unreachable|dns[_\s-]+failure|name[_\s-]+or[_\s-]+service[_\s-]+not[_\s-]+known)\b", re.IGNORECASE)),
    ("timeout", re.compile(r"\b(?:timed[_\s-]+out|read[_\s-]+timeout|connect[_\s-]+timeout)\b", re.IGNORECASE)),
)

# Non-infrastructure errors (bad input, missing resource, auth/policy denial)
# should never trigger an automatic infrastructure pause.
_NON_INFRA_RE = re.compile(
    r"\b(?:http\s*40[0134]|invalid[_\s-]+argument|validation[_\s-]+error|not[_\s-]+found|"
    r"permission[_\s-]+denied|unauthorized|forbidden|missing[_\s-]+required|unknown[_\s-]+action)\b",
    re.IGNORECASE,
)

_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "will", "about",
    "your", "into", "when", "what", "wait", "waiting", "reply", "answer", "question",
    "questions", "please", "thanks", "task", "check", "update", "just", "also",
})


_ACTIONABLE_VERB_RE = re.compile(
    r"\b(?:"
    r"create|build|make|add|fix|update|edit|refactor|write|draft|prepare|generate|export|import|convert|check|verify|test|run|send|review|analyze|compare|research|find|remove|delete|rename|schedule|deploy|summarize|"
    r"створи|створіть|зроби|зробіть|додай|додайте|виправ|виправте|онови|оновіть|напиши|напишіть|підготуй|підготуйте|перевір|перевірте|протестуй|запусти|запустіть|експортуй|імпортуй|надішли|надішліть|проаналізуй|порівняй|досліди|знайди|видали|перейменуй|перероби|"
    r"utwórz|zrób|dodaj|napraw|zaktualizuj|napisz|przygotuj|sprawdź|przetestuj|uruchom|wyeksportuj|wyślij|przeanalizuj|porównaj|znajdź|usuń|zmień"
    r")\b",
    re.IGNORECASE,
)


def _clean(text: Any, max_chars: int = MAX_ITEM_CHARS, *, allow_newlines: bool = False) -> str:
    raw = _CTRL_RE.sub("", str(text or ""))
    if allow_newlines:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    else:
        raw = re.sub(r"\s+", " ", raw).strip()
    if len(raw) > max_chars:
        return raw[: max(1, max_chars - 1)].rstrip() + "…"
    return raw


def _clean_list(items: Any, *, max_items: int = MAX_LIST_ITEMS, max_chars: int = MAX_ITEM_CHARS) -> list[str]:
    if not items:
        return []
    if isinstance(items, str):
        items = [items]
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        val = _clean(raw, max_chars=max_chars)
        if not val:
            continue
        key = val.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(val)
        if len(out) >= max_items:
            break
    return out


def _tokens(text: str) -> set[str]:
    return {w.casefold() for w in _WORD_RE.findall(text or "") if w.casefold() not in _STOP_WORDS}


def detect_infra_error(text: str) -> str:
    """Return a short canonical infra error code if `text` indicates a transient outage."""
    sample = str(text or "")[:1200]
    if not sample or sample.startswith(("No note titled ", "No file at ", "No image attachment ")) or _NON_INFRA_RE.search(sample):
        return ""
    for code, pat in _INFRA_ERROR_PATTERNS:
        if pat.search(sample):
            return code
    return ""


def _tasks_key(being_id: str) -> str:
    return f"task_continuity:tasks:{being_id}"


def _guidance_key(being_id: str) -> str:
    return f"task_continuity:guidance:{being_id}"


_TASK_REFERENCE = re.compile(
    r"(?:(?<!\w)(?:task|завдання|задача|zadanie)\s*[#№]?|^\s*[#№])\s*(\d{1,18})(?!\w)", re.I,
)


def _task_references(text: str) -> set[int]:
    # PR, issue, message and job numbers belong to different namespaces.
    return {int(i) for i in _TASK_REFERENCE.findall(text)}


_DEFER_REPLY = re.compile(
    r"\b(?:still waiting|wait for|hold off|not yet|status|do not|don['’]t|"
    r"ще чекаю|почекай|зачекай|ще ні|статус|не (?:роби|продовжуй|починай|запускай)|"
    r"poczekaj|jeszcze nie|nie (?:rób|kontynuuj|zaczynaj))\b", re.I,
)


def _external_event_is_relevant(
    task: dict[str, Any], *, sender: str = "", text: str = "", channel: str = "", being_name: str = "",
    matching_question: bool = False,
) -> bool:
    wait = task.get("external_wait") or {}
    expected = str(wait.get("waiting_for") or "").strip().casefold()
    actual = sender.strip().casefold()
    owners = {"owner", "creator"}
    if not expected or not actual or not text.strip():
        return False
    if actual != expected and not {expected, actual} <= owners:
        return False
    wanted = str(wait.get("channel") or "").strip().casefold()
    via = channel.strip().casefold()
    if wanted == "peer_chat" and via == "federation":
        via = "peer_chat"
    if wanted and via != wanted and not (
        wanted in owners and actual in owners and via in owners | {"web", "cli", "telegram", "telegram_voice", "email"}
    ):
        return False
    if not matching_question:
        if "?" in text or _DEFER_REPLY.search(text):
            return False
        body = _TASK_REFERENCE.sub("", text)
        if not re.search(r"\w", body):
            return False
    refs = _task_references(text)
    if refs:
        return refs == {int(task["id"])}
    topic = [wait.get("topic", ""), task["title"], *wait.get("questions", [])]
    overlap = _tokens(text) & _tokens(" ".join(topic))
    return any(not _ACTIONABLE_VERB_RE.fullmatch(w) for w in overlap)


def _one_match(labels: list[str], query: str) -> str | None:
    needle = _clean(query).casefold()
    if not needle:
        return None
    exact = [s for s in labels if s.casefold() == needle]
    matches = exact or [s for s in labels if needle in s.casefold()]
    return matches[0] if len(matches) == 1 else None


class TaskContinuityManager:
    """Atomic KV-backed manager for structured owner tasks and standing guidance."""

    def __init__(self, store: Store) -> None:
        self.store = store

    # ---- Low-level transactional KV helpers ----

    def _load_state(self, conn: Any, being_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (_tasks_key(being_id),)).fetchone()
        if not row or not row["value"]:
            return {"next_id": 1, "tasks": []}
        try:
            data = json.loads(row["value"])
            if not isinstance(data, dict):
                return {"next_id": 1, "tasks": []}
            tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
            next_id = max(1, int(data.get("next_id") or (max((int(t.get("id") or 0) for t in tasks), default=0) + 1)))
            return {"next_id": next_id, "tasks": tasks}
        except (TypeError, ValueError, json.JSONDecodeError):
            return {"next_id": 1, "tasks": []}

    def _save_state(self, conn: Any, being_id: str, state: dict[str, Any]) -> None:
        tasks = list(state.get("tasks") or [])
        if len(tasks) > MAX_TASKS_STORED:
            # Drop oldest terminal tasks first so active/blocked tasks are preserved.
            active = [t for t in tasks if t.get("status") not in TERMINAL_TASK_STATUSES]
            terminal = [t for t in tasks if t.get("status") in TERMINAL_TASK_STATUSES]
            keep_terminal = max(0, MAX_TASKS_STORED - len(active))
            state["tasks"] = (terminal[-keep_terminal:] if keep_terminal else []) + active
        payload = json.dumps(state, ensure_ascii=False)
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (_tasks_key(being_id), payload, utc_now()),
        )

    def _load_guidance(self, conn: Any, being_id: str) -> dict[str, dict[str, Any]]:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (_guidance_key(being_id),)).fetchone()
        if not row or not row["value"]:
            return {}
        try:
            data = json.loads(row["value"])
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}

    def _save_guidance(self, conn: Any, being_id: str, data: dict[str, dict[str, Any]]) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (_guidance_key(being_id), payload, utc_now()),
        )

    @staticmethod
    def _find(state: dict[str, Any], task_id: int) -> dict[str, Any] | None:
        tid = int(task_id or 0)
        for t in state["tasks"]:
            if int(t.get("id") or 0) == tid:
                return t
        return None

    # ---- Standing guidance (persistent rules, never expire like finite tasks) ----

    def save_guidance(self, being_id: str, key: str, text: str) -> dict[str, Any]:
        gkey = re.sub(r"[^a-z0-9_-]+", "-", _clean(key, 60).casefold()).strip("-_")
        gtext = _clean(text, MAX_GUIDANCE_CHARS, allow_newlines=True)
        if not gkey or not gtext:
            return {"ok": False, "error": "guidance_key_and_text_required"}
        with self.store.tx() as c:
            items = self._load_guidance(c, being_id)
            if gkey not in items and len(items) >= MAX_GUIDANCE_ITEMS:
                return {"ok": False, "error": "guidance_limit_reached", "limit": MAX_GUIDANCE_ITEMS}
            now = utc_now()
            entry = {
                "key": gkey,
                "text": gtext,
                "updated_at": now,
            }
            items[gkey] = entry
            self._save_guidance(c, being_id, items)
        return {"ok": True, "guidance": entry}

    def list_guidance(self, being_id: str) -> list[dict[str, Any]]:
        with self.store.tx() as c:
            items = self._load_guidance(c, being_id)
        return [items[k] for k in sorted(items)]

    def remove_guidance(self, being_id: str, key: str) -> dict[str, Any]:
        gkey = re.sub(r"[^a-z0-9_-]+", "-", _clean(key, 60).casefold()).strip("-_")
        with self.store.tx() as c:
            items = self._load_guidance(c, being_id)
            if gkey not in items:
                return {"ok": False, "error": "guidance_not_found", "key": gkey}
            removed = items.pop(gkey)
            self._save_guidance(c, being_id, items)
        return {"ok": True, "removed": removed}

    # ---- Task queries ----

    def list_tasks(
        self,
        being_id: str,
        *,
        include_terminal: bool = False,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        want = str(status or "").strip().casefold()
        with self.store.tx() as c:
            tasks = list(self._load_state(c, being_id)["tasks"])
        if want:
            tasks = [t for t in tasks if t.get("status") == want]
        elif not include_terminal:
            tasks = [t for t in tasks if t.get("status") not in TERMINAL_TASK_STATUSES]
        priority = {
            "in_progress": 0,
            "awaiting_review": 1,
            "infra_paused": 2,
            "waiting_external": 3,
            "blocked": 4,
            "completed": 5,
            "cancelled": 6,
        }
        tasks.sort(key=lambda t: (priority.get(str(t.get("status") or ""), 9), int(t.get("id") or 0)))
        return tasks

    def get_task(self, being_id: str, task_id: int) -> dict[str, Any] | None:
        with self.store.tx() as c:
            found = self._find(self._load_state(c, being_id), task_id)
            return dict(found) if found else None

    def has_active_tasks(self, being_id: str) -> bool:
        return any(t.get("status") in ACTIVE_TASK_STATUSES for t in self.list_tasks(being_id))

    def active_background_jobs_count(self, being_id: str) -> int:
        row = self.store.query_one(
            "SELECT COUNT(*) AS n FROM background_tasks WHERE being_id = ? AND status IN ('queued', 'running')",
            (being_id,),
        )
        return int(row["n"]) if row else 0

    def related_task(self, being_id: str, message: str) -> int | None:
        """Legacy tool failures can be associated only with an unambiguous owner request."""
        refs = _task_references(message)
        candidates = [t for t in self.list_tasks(being_id) if t["status"] == "in_progress"]
        words = {w for w in _tokens(message) if w != "new" and not _ACTIONABLE_VERB_RE.fullmatch(w)}
        matches = [t["id"] for t in candidates if (
            refs == {t["id"]} if refs else words & _tokens(t["title"])
        )]
        return matches[0] if len(matches) == 1 else None

    def primary_working_task(self, being_id: str) -> dict[str, Any] | None:
        tasks = self.list_tasks(being_id)
        for st in ("in_progress", "awaiting_review"):
            for t in tasks:
                if t.get("status") == st:
                    return t
        return None

    # ---- Task lifecycle mutations ----

    def start_task(
        self,
        being_id: str,
        title: str,
        *,
        spec: str = "",
        pending_steps: list[str] | None = None,
        criteria: list[str] | None = None,
        max_continuations: int = DEFAULT_MAX_CONTINUATIONS,
        source_ref: str = "",
    ) -> dict[str, Any]:
        clean_title = _clean(title, MAX_TITLE_CHARS)
        if not clean_title:
            return {"ok": False, "error": "title_required"}
        clean_ref = _clean(source_ref, 120)
        clean_spec = _clean(spec, MAX_SPEC_CHARS, allow_newlines=True)
        steps = _clean_list(pending_steps)
        crit_items = [{"text": txt, "verified": False} for txt in _clean_list(criteria)]
        max_cont = max(1, min(50, int(max_continuations or DEFAULT_MAX_CONTINUATIONS)))

        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            # Deduplicate by source_ref or active identical title.
            for existing in state["tasks"]:
                if clean_ref and existing.get("source_ref") == clean_ref:
                    return {"ok": True, "reused_existing": True, "task": dict(existing)}
                if (
                    existing.get("status") in ACTIVE_TASK_STATUSES
                    and str(existing.get("title") or "").casefold() == clean_title.casefold()
                ):
                    return {"ok": True, "reused_existing": True, "task": dict(existing)}

            now = utc_now()
            tid = int(state["next_id"])
            state["next_id"] = tid + 1
            task: dict[str, Any] = {
                "id": tid,
                "being_id": being_id,
                "title": clean_title,
                "spec": clean_spec,
                "status": "in_progress",
                "source_ref": clean_ref,
                "pending_steps": steps,
                "completed_steps": [],
                "criteria": crit_items,
                "next_action": steps[0] if steps else "",
                "continuation_attempts": 0,
                "max_continuations": max_cont,
                "blocked_reason": "",
                "infra_block": None,
                "external_wait": None,
                "notes": [],
                "created_at": now,
                "updated_at": now,
            }
            state["tasks"].append(task)
            self._save_state(c, being_id, state)
        return {"ok": True, "reused_existing": False, "task": dict(task)}

    def update_task(
        self,
        being_id: str,
        task_id: int,
        *,
        add_step: str | None = None,
        complete_step: str | None = None,
        add_criterion: str | None = None,
        verify_criterion: str | None = None,
        next_action: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            made_progress = False
            pending, done = task["pending_steps"], task["completed_steps"]
            previous = pending[0] if pending else ""
            if add_step:
                step = _clean(add_step)
                if step and all(s.casefold() != step.casefold() for s in pending + done):
                    pending.append(step)
            if complete_step is not None:
                match = _one_match(pending + done, complete_step)
                if not match:
                    return {"ok": False, "error": "unknown_or_ambiguous_step"}
                if match in pending:
                    pending.remove(match)
                    done.append(match)
                    made_progress = True
            if task["next_action"] == previous or (made_progress and task["next_action"] in done):
                task["next_action"] = pending[0] if pending else ""
            if add_criterion:
                ctext = _clean(add_criterion)
                if ctext and all(str(cr.get("text") or "").casefold() != ctext.casefold() for cr in task["criteria"]):
                    task["criteria"].append({"text": ctext, "verified": False})
            if verify_criterion is not None:
                match = _one_match([cr["text"] for cr in task["criteria"]], verify_criterion)
                if not match:
                    return {"ok": False, "error": "unknown_or_ambiguous_criterion"}
                criterion = next(cr for cr in task["criteria"] if cr["text"] == match)
                if not criterion["verified"]:
                    criterion["verified"] = made_progress = True
            if next_action is not None:
                task["next_action"] = _clean(next_action)
            if note:
                nt = _clean(note)
                if nt:
                    task["notes"] = (task.get("notes") or [])[-9:] + [nt]
            if made_progress:
                task["continuation_attempts"] = 0
                if task.get("status") == "infra_paused":
                    if next_action is None:
                        task["next_action"] = next(iter(task["pending_steps"]), "Continue task.")
                    task["status"] = "in_progress"
                    task["infra_block"] = None
                    task["blocked_reason"] = ""
            task["updated_at"] = utc_now()
            self._save_state(c, being_id, state)
        return {"ok": True, "made_progress": made_progress, "task": dict(task)}

    def wait_external(
        self,
        being_id: str,
        task_id: int,
        *,
        waiting_for: str,
        channel: str = "",
        topic: str = "",
        reason: str = "",
        questions: list[str] | None = None,
        cursor: str = "",
    ) -> dict[str, Any]:
        who = _clean(waiting_for, 80)
        if not who:
            return {"ok": False, "error": "waiting_for_required"}
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            prev_wait = task.get("external_wait") or {}
            kept_questions = _clean_list(questions) if questions is not None else list(prev_wait.get("questions") or [])
            now = utc_now()
            task["status"] = "waiting_external"
            task["blocked_reason"] = ""
            task["infra_block"] = None
            task["external_wait"] = {
                "waiting_for": who,
                "channel": _clean(channel, 40).casefold(),
                "topic": _clean(topic, 160),
                "reason": _clean(reason, 200),
                "questions": kept_questions,
                "last_cursor": _clean(cursor, 80) or str(prev_wait.get("last_cursor") or ""),
                "seen_cursors": list(prev_wait.get("seen_cursors") or [])[-20:],
                "since": now,
            }
            if kept_questions:
                task["next_action"] = f"Waiting for {who}; pending questions: {len(kept_questions)}"
            else:
                task["next_action"] = f"Waiting for external reply from {who}"
            task["updated_at"] = now
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task)}

    def resume_external(
        self,
        being_id: str,
        *,
        task_id: int | None = None,
        channel: str = "",
        sender: str = "",
        text: str = "",
        cursor: str = "",
        being_name: str = "",
    ) -> list[dict[str, Any]]:
        """Atomically resume `waiting_external` tasks matching an incoming external event."""
        cur = _clean(cursor, 80)
        resumed: list[dict[str, Any]] = []
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            now = utc_now()
            for task in state["tasks"]:
                if task.get("status") != "waiting_external":
                    continue
                if task_id is not None and int(task.get("id") or 0) != int(task_id):
                    continue
                wait = task.get("external_wait") or {}
                seen = list(wait.get("seen_cursors") or [])
                if cur and (cur in seen or cur == str(wait.get("last_cursor") or "")):
                    continue
                if not _external_event_is_relevant(
                    task, sender=sender, text=text, channel=channel, being_name=being_name,
                ):
                    continue
                if cur:
                    seen.append(cur)
                    wait["seen_cursors"] = seen[-20:]
                    wait["last_cursor"] = cur
                # Preserve pending questions in the record so the resumed wake still sees them.
                task["external_wait"] = wait
                task["status"] = "in_progress"
                task["continuation_attempts"] = 0
                task["blocked_reason"] = ""
                task["infra_block"] = None
                task["next_action"] = f"External reply received from {_clean(sender or wait.get('waiting_for') or 'external', 80)}; continue task."
                task["updated_at"] = now
                resumed.append(dict(task))
            if len(resumed) > 1:
                return []  # ambiguous reply; discard the unsaved changes
            if resumed:
                self._save_state(c, being_id, state)
        return resumed

    def pause_infra(
        self,
        being_id: str,
        task_id: int,
        *,
        tool_name: str,
        error_code: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Pause a task due to transient infrastructure failure while preserving retry budget."""
        tname = _clean(tool_name, 60) or "tool"
        ecode = _clean(error_code, 60) or "infra_unavailable"
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            now = utc_now()
            task["status"] = "infra_paused"
            task["infra_block"] = {
                "tool": tname,
                "error_code": ecode,
                "reason": _clean(reason, 200),
                "paused_at": now,
            }
            task["blocked_reason"] = f"infra_block:{tname}:{ecode}"
            task["next_action"] = (
                f"Paused due to transient infrastructure error ({tname}: {ecode}); "
                f"retry budget preserved ({task['continuation_attempts']}/{task['max_continuations']})."
            )
            task["updated_at"] = now
            self._save_state(c, being_id, state)
        return {"ok": True, "infra_paused": True, "task": dict(task)}

    def resume_task(self, being_id: str, task_id: int, *, next_action: str = "") -> dict[str, Any]:
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            task["status"] = "in_progress"
            task["continuation_attempts"] = 0
            task["blocked_reason"] = ""
            task["infra_block"] = None
            task["next_action"] = _clean(next_action) or next(iter(task["pending_steps"]), "Continue task.")
            task["updated_at"] = utc_now()
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task)}

    def complete_task(
        self,
        being_id: str,
        task_id: int,
        *,
        summary: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] == "completed":
                return {"ok": True, "unchanged": True, "task": dict(task)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            unverified = [str(cr.get("text") or "") for cr in (task.get("criteria") or []) if not cr.get("verified")]
            if unverified and not force:
                return {
                    "ok": False,
                    "error": "unverified_criteria",
                    "task_id": int(task_id),
                    "unverified_criteria": unverified,
                }
            now = utc_now()
            task["status"] = "completed"
            task["blocked_reason"] = ""
            task["infra_block"] = None
            task["next_action"] = ""
            if summary:
                task["completion_summary"] = _clean(summary, 500)
            task["completed_at"] = now
            task["updated_at"] = now
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task)}

    def cancel_task(self, being_id: str, task_id: int, *, reason: str = "") -> dict[str, Any]:
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] == "cancelled":
                return {"ok": True, "unchanged": True, "task": dict(task)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_already_terminal", "status": task["status"]}
            now = utc_now()
            task["status"] = "cancelled"
            task["blocked_reason"] = _clean(reason, 200)
            task["infra_block"] = None
            task["next_action"] = ""
            task["updated_at"] = now
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task)}

    def record_episode_outcome(
        self,
        being_id: str,
        task_id: int,
        *,
        made_progress: bool = False,
        infra_block: tuple[str, str] | None = None,
        active_bg_jobs: int | None = None,
    ) -> dict[str, Any]:
        """Update continuation accounting after an episode finishes.

        Explicit transitions made since the attempt always take precedence.
        """
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] != "in_progress":
                return {"ok": True, "unchanged": True, "status": task["status"], "task": dict(task)}
            if infra_block and infra_block[1]:
                return self.pause_infra(being_id, task_id, tool_name=infra_block[0], error_code=infra_block[1])
            if active_bg_jobs is None:
                # Unlinked legacy jobs can only be attributed to a sole task.
                active = [t for t in state["tasks"] if t["status"] in ACTIVE_TASK_STATUSES]
                active_bg_jobs = self.active_background_jobs_count(being_id) if len(active) == 1 else 0
            if active_bg_jobs > 0:
                return {"ok": True, "waiting_background_job": True, "task": dict(task)}
            if made_progress:
                task["continuation_attempts"] = 0
                task["blocked_reason"] = ""
                task["updated_at"] = utc_now()
                self._save_state(c, being_id, state)
                return {"ok": True, "reset_attempts": True, "task": dict(task)}
            attempts = int(task.get("continuation_attempts") or 0) + 1
            limit = max(1, int(task.get("max_continuations") or DEFAULT_MAX_CONTINUATIONS))
            task["continuation_attempts"] = attempts
            if attempts > limit:
                task["status"] = "blocked"
                task["blocked_reason"] = f"max_continuations_exceeded:{limit}"
                task["next_action"] = "Blocked after unproductive continuations; awaiting owner guidance or resume."
            task["updated_at"] = utc_now()
            self._save_state(c, being_id, state)
            return {"ok": True, "blocked": task["status"] == "blocked", "task": dict(task)}

    # ---- Compact prompt rendering (returns "" when empty) ----

    def render_for_context(self, being_id: str, *, max_tasks: int = 6) -> str:
        guidance = self.list_guidance(being_id)
        tasks = self.list_tasks(being_id)
        if not guidance and not tasks:
            return ""

        lines: list[str] = []
        if guidance:
            lines.append("## Standing Guidance")
            for item in guidance:
                lines.append(f"- [{item['key']}] {item['text']}")

        if tasks:
            if lines:
                lines.append("")
            lines.append("## Active Tasks")
            lines.append("Use task_control work with the task_id when continuing a task, before other tools. "
                         "Switch with work when changing tasks. Do not select one for unrelated conversation.")
            badges: list[str] = []
            for t in tasks[:max_tasks]:
                st = str(t.get("status") or "")
                if st == "in_progress":
                    badges.append(f"#{t['id']}[WORKING]")
                elif st == "waiting_external":
                    who = (t.get("external_wait") or {}).get("waiting_for") or "external"
                    badges.append(f"#{t['id']}[WAITING_EXTERNAL:{who}]")
                elif st == "infra_paused":
                    tool = (t.get("infra_block") or {}).get("tool") or "tool"
                    badges.append(f"#{t['id']}[INFRA_PAUSED:{tool}]")
                else:
                    badges.append(f"#{t['id']}[{st.upper()}]")
            lines.append("Portfolio: " + " · ".join(badges))
            for t in tasks[:max_tasks]:
                lines.append(
                    f"- **#{t['id']} [{str(t['status']).upper()}]** {t['title']} "
                    f"(attempts {t['continuation_attempts']}/{t['max_continuations']})"
                )
                if t.get("external_wait"):
                    wait = t.get("external_wait") or {}
                    qs = wait.get("questions") or []
                    if qs:
                        lines.append("  Pending questions: " + "; ".join(qs[:5]))
                if t.get("status") == "infra_paused":
                    ib = t.get("infra_block") or {}
                    lines.append(f"  Infrastructure pause: {ib.get('tool') or 'tool'} ({ib.get('error_code') or 'unavailable'}) — retry budget preserved.")
                if t.get("pending_steps"):
                    lines.append("  Pending steps: " + "; ".join(t["pending_steps"][:5]))
                unverified = [cr["text"] for cr in (t.get("criteria") or []) if not cr.get("verified")]
                if unverified:
                    lines.append("  Unverified criteria: " + "; ".join(unverified[:5]))
                if t.get("next_action"):
                    lines.append(f"  Next: {t['next_action']}")
        return "\n".join(lines).strip()
