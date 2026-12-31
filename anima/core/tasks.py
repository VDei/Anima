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

import hashlib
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

# Multilingual (EN / UK / PL) intent classification patterns.
_EXPLICIT_RUN_REF_RE = re.compile(r"\b(run[_-][a-z0-9]{6,}|seq[_-][a-z0-9]{6,})\b", re.IGNORECASE)
_EXPLICIT_NEW_TASK_RE = re.compile(
    r"\b(?:new\s+task|separate\s+task|start\s+a\s+new|нове\s+завдання|окреме\s+завдання|nowe\s+zadanie|osobne\s+zadanie)\b",
    re.IGNORECASE,
)
_NEGATION_BEFORE_NEW_RE = re.compile(r"\b(?:not|not\s+a|не|без|а\s+не|nie)\s*$", re.IGNORECASE)

_STANDING_GUIDANCE_RE = re.compile(
    r"\b(?:"
    r"always\s+(?:verify|check|respond|reply|keep|use|run|follow|remember\s+to)|"
    r"from\s+now\s+on|standing\s+(?:rule|guidance|instruction)|working\s+principle|as\s+a\s+rule|"
    r"завжди\s+(?:перевіряй|відповідай|дотримуйся|пам’ятай|пам'ятай|використовуй|запускай)|"
    r"відтепер|надалі|постійне\s+правило|принцип\s+роботи|"
    r"zawsze\s+(?:sprawdzaj|odpowiadaj|stosuj|pamiętaj|uruchamiaj)|od\s+teraz|stała\s+zasada"
    r")\b",
    re.IGNORECASE,
)

_ACTIONABLE_VERB_RE = re.compile(
    r"\b(?:"
    r"create|build|make|add|fix|update|edit|refactor|write|draft|prepare|generate|export|import|convert|check|verify|test|run|send|review|analyze|compare|research|find|remove|delete|rename|schedule|deploy|summarize|"
    r"створи|створіть|зроби|зробіть|додай|додайте|виправ|виправте|онови|оновіть|напиши|напишіть|підготуй|підготуйте|перевір|перевірте|протестуй|запусти|запустіть|експортуй|імпортуй|надішли|надішліть|проаналізуй|порівняй|досліди|знайди|видали|перейменуй|перероби|"
    r"utwórz|zrób|dodaj|napraw|zaktualizuj|napisz|przygotuj|sprawdź|przetestuj|uruchom|wyeksportuj|wyślij|przeanalizuj|porównaj|znajdź|usuń|zmień"
    r")\b",
    re.IGNORECASE,
)

_ACCEPTANCE_RE = re.compile(
    r"\b(?:"
    r"looks\s+(?:good|great)|lgtm|approved?|accepted?|well\s+done|good\s+job|great\s+work|perfect|awesome|nice\s+work|"
    r"чудово|супер|відмінно|прийнято|підходить|молодець|гарна\s+робота|все\s+ок|все\s+добре|дякую|"
    r"świetnie|super|zaakceptowano|dobra\s+robota|wygląda\s+dobrze|dziękuję"
    r")\b",
    re.IGNORECASE,
)

_SOCIAL_ONLY_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening|night)|thanks?|thank\s+you|ok|okay|got\s+it|bye|"
    r"привіт|вітаю|добрий\s+(?:ранок|день|вечір)|на\s+добраніч|дякую|спасибі|добре|ок|зрозуміло|па-?па|"
    r"cześć|hej|dzień\s+dobry|dzięki|dziękuję|ok|dobrze|pa)[\s!.?,]*$",
    re.IGNORECASE,
)

_PRIORITY_CANCEL_RE = re.compile(
    r"(?:(?:immediately|now|urgently|негайно|терміново|natychmiast)\s+)?"
    r"(?:cancel|stop|abort|скасуй|скасуйте|зупини|зупиніть|перерви|anuluj|zatrzymaj|przerwij)\s+"
    r"(?:(?:job|run|запуск|процес|zadanie)\s+#?([1-9][0-9]{0,18})|"
    r"(?:(?:job|run|запуск|процес|zadanie)\s+)?((?:run|seq)[_-][a-z0-9]{6,80}))[.!]?",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(r"(?:\n+|[.!?;]+\s+|\b(?:but|however|also|але|проте|також|а\s+ще|ale|również)\b)", re.IGNORECASE)


def _strip_combining(text: str) -> str:
    """Remove combining stress marks (U+0301/U+0300) without mangling Cyrillic й or Polish diacritics."""
    return str(text or "").replace("\u0301", "").replace("\u0300", "")


def _normalize_intent_text(text: str) -> str:
    return re.sub(r"\s+", " ", _strip_combining(text)).strip()


def classify_task_intent(text: str, *, previous_being_message: str = "") -> dict[str, Any]:
    """Classify a creator message as actionable task, standing guidance, acceptance, or social chat.

    Supports English, Ukrainian, and Polish phrasing with combining-mark normalization
    and mixed-message handling (e.g. praise followed by a new concrete request).
    """
    norm = _normalize_intent_text(text)
    if not norm:
        return {"is_task": False, "kind": "empty", "reason": "empty", "confidence": 1.0, "matched": []}

    if _SOCIAL_ONLY_RE.match(norm):
        return {"is_task": False, "kind": "social", "reason": "social_only", "confidence": 0.98, "matched": ["social"]}

    # Explicit standing guidance without a concrete one-off artifact/task ref
    m_stand = _STANDING_GUIDANCE_RE.match(norm) if "?" not in norm else None
    has_task_ref = bool(_task_references(norm) or _EXPLICIT_RUN_REF_RE.search(norm))
    if m_stand and not has_task_ref:
        return {
            "is_task": False,
            "kind": "standing_guidance",
            "reason": "standing_guidance",
            "confidence": 0.92,
            "matched": [m_stand.group(0)],
        }

    # Check mixed clauses: if any clause has an actionable verb, treat as actionable
    # and derive title from the actionable clause (ignoring leading praise).
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(norm) if c.strip()]
    action_clauses = []
    for clause in clauses:
        if _EXPLICIT_NEW_TASK_RE.match(clause):
            action_clauses.append(clause)
            continue
        direct = re.sub(
            r"^(?:(?:task|завдання|задача|zadanie)\s*[#№]?|[#№])\s*\d+[\s,.:—-]+", "", clause, flags=re.I,
        )
        direct = re.sub(
            r"^(?:(?:can you|could you|would you|please|будь ласка|прошу|proszę)[, ]+)+", "", direct, flags=re.I,
        )
        if _ACTIONABLE_VERB_RE.match(direct):
            action_clauses.append(clause)
    if action_clauses:
        matched = [m.group(0) for m in _ACTIONABLE_VERB_RE.finditer(action_clauses[0])][:3]
        return {
            "is_task": True,
            "kind": "task",
            "reason": "actionable_request",
            "confidence": 0.9,
            "matched": matched,
            "derived_title": _clean(action_clauses[0], MAX_TITLE_CHARS),
        }

    if has_task_ref and not _SOCIAL_ONLY_RE.match(norm):
        return {
            "is_task": True,
            "kind": "task",
            "reason": "explicit_task_followup",
            "confidence": 0.95,
            "matched": ["explicit_ref"],
            "derived_title": _clean(norm, MAX_TITLE_CHARS),
        }

    if _ACCEPTANCE_RE.search(norm):
        return {
            "is_task": False,
            "kind": "acceptance",
            "reason": "acceptance_of_result",
            "confidence": 0.88,
            "matched": ["acceptance"],
        }

    # Short soft follow-up immediately after a question/wait from the resident
    if previous_being_message and "?" in previous_being_message and len(norm.split()) <= 12:
        return {
            "is_task": False,
            "kind": "reply",
            "reason": "conversational_reply",
            "confidence": 0.75,
            "matched": [],
        }

    return {"is_task": False, "kind": "chat", "reason": "no_actionable_request", "confidence": 0.82, "matched": []}


def parse_priority_command(text: str) -> dict[str, Any] | None:
    """Detect an explicit owner priority control command targeting a specific run/job ID."""
    norm = _normalize_intent_text(text)
    if not norm:
        return None
    m_run = _PRIORITY_CANCEL_RE.fullmatch(norm)
    if m_run:
        return {
            "command": "cancel_job",
            "job_id": m_run.group(1) or m_run.group(2),
            "urgent": True,
        }
    return None


def select_best_active_task(
    tasks: list[dict[str, Any]],
    text: str,
    *,
    previous_being_message: str = "",
    run_to_task: dict[str, int] | None = None,
) -> tuple[dict[str, Any] | None, float, str]:
    """Deterministically route an owner follow-up message across concurrent active tasks.

    Precedence:
    1. Explicit task ID (`task #42`, `завдання №42`, `zadanie 42`)
    2. Explicit background run ID mapped to a task
    3. Unnegated explicit new-task directive -> returns `(None, 0.0, 'explicit_new_task')`
    4. Topical token overlap + waiting-on-owner boost + previous-message context boost
       (avoids lowest-ID hijack when multiple tasks are active).
    """
    active = [t for t in tasks if t.get("status") in ACTIVE_TASK_STATUSES]
    by_id = {int(t["id"]): t for t in active}
    norm = _normalize_intent_text(text)
    refs = _task_references(norm)
    runs = set(_EXPLICIT_RUN_REF_RE.findall(norm))
    if refs or runs:
        targets = refs | {(run_to_task or {}).get(run) for run in runs}
        if len(targets) != 1 or None in targets or not targets <= by_id.keys():
            return None, 0.0, "unresolved_reference"
        target = by_id[next(iter(targets))]
        return (target, 1000.0, "explicit_task_id") if refs else (target, 900.0, "explicit_run_id")
    if not active:
        return None, 0.0, "no_active_tasks"

    for m_new in _EXPLICIT_NEW_TASK_RE.finditer(norm):
        pre = norm[max(0, m_new.start() - 18) : m_new.start()]
        if not _NEGATION_BEFORE_NEW_RE.search(pre):
            return None, 0.0, "explicit_new_task"

    msg_tokens = _tokens(norm)
    prev_tokens = _tokens(_normalize_intent_text(previous_being_message)) if previous_being_message else set()

    best: dict[str, Any] | None = None
    best_score = 0.0
    for t in active:
        task_text = _normalize_intent_text(
            " ".join([
                str(t.get("title") or ""),
                str(t.get("spec") or ""),
                " ".join(str(s) for s in (t.get("pending_steps") or [])),
                str((t.get("external_wait") or {}).get("topic") or ""),
            ])
        )
        t_tokens = _tokens(task_text)
        overlap = len({w for w in msg_tokens & t_tokens if not _ACTIONABLE_VERB_RE.fullmatch(w)})
        if not overlap:
            continue
        prev_overlap = len(prev_tokens & t_tokens) if prev_tokens else 0
        wait = t.get("external_wait") or {}
        waiting_on_owner = (
            t.get("status") == "waiting_external"
            and str(wait.get("waiting_for") or "").casefold() in ("creator", "owner")
        )
        score = overlap * 10.0 + min(prev_overlap, 3) * 3.0
        if waiting_on_owner and (overlap > 0 or prev_overlap > 0):
            score += 8.0
        if t.get("status") == "in_progress" and overlap > 0:
            score += 2.0
        if score <= 0.0:
            continue
        # Deterministic tie-break: higher score, then more recently updated, then higher ID.
        if best is None or (
            score,
            str(t.get("updated_at") or ""),
            int(t.get("id") or 0),
        ) > (
            best_score,
            str(best.get("updated_at") or ""),
            int(best.get("id") or 0),
        ):
            best = t
            best_score = score

    if best is None:
        return None, 0.0, "no_matching_task"
    return best, best_score, "matched_active_task"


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


class IdempotencyLedger:
    """KV-backed idempotency ledger mapping `Idempotency-Key` + canonical payload SHA-256.

    - Same key + same payload -> `status='replayed'` with cached response.
    - Same key + different payload -> `status='conflict'` (HTTP 409 semantics).
    - New key -> reserves and stores the response atomically.
    """

    def __init__(self, store: Store, *, namespace: str = "default", max_entries: int = 500) -> None:
        self.store = store
        self.kv_key = f"idempotency_ledger:{_clean(namespace, 40) or 'default'}"
        self.max_entries = max(10, int(max_entries))

    @staticmethod
    def payload_sha256(payload: Any) -> str:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def check_or_record(self, key: str, payload: Any, *, response: Any = None, lookup_only: bool = False) -> dict[str, Any]:
        idem_key = _clean(key, 128)
        if not idem_key:
            return {"ok": False, "status": "missing_key"}
        digest = self.payload_sha256(payload)
        with self.store.tx() as c:
            row = c.execute("SELECT value FROM kv WHERE key = ?", (self.kv_key,)).fetchone()
            try:
                data = json.loads(row["value"]) if row and row["value"] else {}
                if not isinstance(data, dict):
                    data = {}
            except (TypeError, ValueError, json.JSONDecodeError):
                data = {}
            existing = data.get(idem_key)
            if isinstance(existing, dict):
                if existing.get("payload_sha256") != digest:
                    return {
                        "ok": False,
                        "status": "conflict",
                        "http_status": 409,
                        "error": "idempotency_payload_mismatch",
                        "key": idem_key,
                    }
                return {
                    "ok": True,
                    "status": "replayed",
                    "http_status": 200,
                    "idempotency_replayed": True,
                    "response": existing.get("response"),
                }
            if lookup_only:
                return {"ok": True, "status": "unseen"}
            if len(data) >= self.max_entries:
                oldest = sorted(data.items(), key=lambda kv: str(kv[1].get("created_at") or ""))[: len(data) - self.max_entries + 1]
                for old_k, _ in oldest:
                    data.pop(old_k, None)
            data[idem_key] = {
                "payload_sha256": digest,
                "response": response,
                "created_at": utc_now(),
            }
            c.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (self.kv_key, json.dumps(data, ensure_ascii=False), utc_now()),
            )
        return {
            "ok": True,
            "status": "recorded",
            "http_status": 200,
            "idempotency_replayed": False,
            "response": response,
        }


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

    # ---- Delegated job linkage & quiet technical notification policy ----

    @staticmethod
    def _job_source(source: str, jid: str) -> str:
        name = str(source or "").strip().casefold()
        # Older callers supplied a run_* ID without a source. Those IDs
        # are external; the native queues share a numeric SQLite sequence.
        if name == "background_task" and _EXPLICIT_RUN_REF_RE.fullmatch(jid):
            return "external"
        return "cli_agent" if name == "cli" else name

    @staticmethod
    def _native_job(c: Any, being_id: str, jid: str, source: str) -> Any:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", jid) or int(jid) > 2**63 - 1:
            return None
        return c.execute(
            "SELECT status FROM background_tasks WHERE id=? AND being_id=? AND (mode='cli')=?",
            (int(jid), being_id, source == "cli_agent"),
        ).fetchone()

    def active_background_jobs_count(self, being_id: str, task_id: int | None = None) -> int:
        """Count each job once. A task only waits for work delegated on its behalf."""
        with self.store.tx() as c:
            tasks = self._load_state(c, being_id)["tasks"]
            live = {str(r["id"]): r["mode"] for r in c.execute(
                "SELECT id, mode FROM background_tasks WHERE being_id=? AND status IN ('queued','running')",
                (being_id,),
            )}
            count = len(live) if task_id is None else 0
            active = [t for t in tasks if t["status"] not in TERMINAL_TASK_STATUSES]
            for t in active:
                if task_id is not None and t["id"] != task_id:
                    continue
                for jid, link in (t.get("linked_jobs") or {}).items():
                    source = self._job_source(link.get("source"), jid)
                    if source not in ("background_task", "cli_agent"):
                        count += 1
                    elif task_id is not None and jid in live and (live[jid] == "cli") == (source == "cli_agent"):
                        count += 1
            # Legacy 'subagent' rows have no parent field. Only a sole task can
            # inherit them. Today's research, check and cli jobs use explicit links.
            if task_id is not None and len(active) == 1 and active[0]["id"] == task_id:
                count += sum(mode == "subagent" and jid not in (active[0].get("linked_jobs") or {})
                             for jid, mode in live.items())
            return count

    def link_background_job(
        self,
        being_id: str,
        task_id: int,
        job_id: str,
        *,
        source: str = "background_task",
        label: str = "",
    ) -> dict[str, Any]:
        jid = str(job_id or "").strip()
        source = self._job_source(source, jid)
        if not re.fullmatch(r"[\w.:-]{1,120}", jid) or not re.fullmatch(r"[\w.:-]{1,40}", source):
            return {"ok": False, "error": "invalid_job_reference"}
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] in TERMINAL_TASK_STATUSES:
                return {"ok": False, "error": "task_is_terminal"}
            if source in ("background_task", "cli_agent"):
                row = self._native_job(c, being_id, jid, source)
                if not row or row["status"] not in ("queued", "running"):
                    return {"ok": False, "error": "job_not_active"}
            for parent in state["tasks"]:
                prior = (parent.get("linked_jobs") or {}).get(jid)
                if not prior:
                    continue
                if self._job_source(prior.get("source"), jid) == source:
                    if parent is task:
                        return {"ok": True, "task": dict(task), "linked_job": prior}
                    return {"ok": False, "error": "job_already_linked"}
                if parent is task:  # Existing KV layout keys links by job ID.
                    return {"ok": False, "error": "job_id_in_use"}
            linked = task.setdefault("linked_jobs", {})
            if len(linked) >= MAX_LIST_ITEMS:
                return {"ok": False, "error": "too_many_linked_jobs"}
            now = utc_now()
            linked[jid] = {"job_id": jid, "source": source, "label": _clean(label, 120), "linked_at": now}
            task["updated_at"] = now
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task), "linked_job": linked[jid]}

    def attach_parent(self, being_id: str, parent_task_id: int | None, job_id: int, source: str) -> None:
        """Called inside admission. Invalid parents must roll back a new job before launch."""
        if parent_task_id is None:
            return
        if not re.fullmatch(r"[1-9][0-9]{0,18}", str(parent_task_id)):
            raise ValueError("Invalid parent_task_id.")
        result = self.link_background_job(being_id, int(parent_task_id), str(job_id), source=source)
        if not result["ok"]:
            raise ValueError(f"Cannot attach parent_task_id: {result['error']}.")

    def on_background_job_finalized(
        self,
        being_id: str,
        job_id: str,
        *,
        status: str = "completed",
        source: str = "background_task",
        summary: str = "",
        emit_owner_notice: bool = False,
    ) -> dict[str, Any]:
        """Release one dependency. Never clear a separate wait, pause or owner's decision."""
        jid = str(job_id or "").strip()
        source = self._job_source(source, jid)
        term = str(status or "").strip().casefold()
        term = {"completed": "done", "canceled": "cancelled"}.get(term, term)
        if term not in ("done", "failed", "cancelled", "interrupted"):
            return {"ok": False, "error": "terminal_status_required", "resumed_tasks": []}
        with self.store.tx() as c:
            if source in ("background_task", "cli_agent"):
                row = self._native_job(c, being_id, jid, source)
                if not row or row["status"] != term:
                    return {"ok": False, "error": "job_status_mismatch", "resumed_tasks": []}
            state = self._load_state(c, being_id)
            matches = [t for t in state["tasks"] if jid in (t.get("linked_jobs") or {})
                       and self._job_source(t["linked_jobs"][jid].get("source"), jid) == source]
            if len(matches) != 1:
                return {"ok": False, "error": "job_not_linked" if not matches else "ambiguous_job", "resumed_tasks": []}
            task = matches[0]
            del task["linked_jobs"][jid]
            resumed = []
            if task["status"] not in TERMINAL_TASK_STATUSES:
                note = _clean(summary or f"Delegated {source} job {jid} finished ({term}).", MAX_ITEM_CHARS)
                task["notes"] = (task.get("notes") or [])[-9:] + [note]
                if not task["linked_jobs"] and task["status"] == "in_progress":
                    task["continuation_attempts"] = 0
                    if not task.get("next_action"):
                        task["next_action"] = f"Check {source} job {jid} ({term}) and continue."
                    resumed.append(task)
                task["updated_at"] = utc_now()
            self._save_state(c, being_id, state)
        return {"ok": True, "job_id": jid, "source": source, "status": term,
                "emit_owner_notice": bool(emit_owner_notice), "resumed_tasks": resumed}

    def finish_native_job(self, c: Any, job_id: int) -> None:
        """Use the actual worker row and the same write transaction as its terminal transition."""
        job = c.execute("SELECT being_id, mode, status FROM background_tasks WHERE id=?", (job_id,)).fetchone()
        if job:
            self.on_background_job_finalized(
                job["being_id"], str(job_id), status=job["status"],
                source="cli_agent" if job["mode"] == "cli" else "background_task",
            )

    def reconcile_native_jobs(self, c: Any) -> None:
        """Settle links saved by an older worker that did not know about task continuity."""
        for row in c.execute("SELECT id FROM beings WHERE EXISTS "
                             "(SELECT 1 FROM kv WHERE key='task_continuity:tasks:' || beings.id)").fetchall():
            being_id = row["id"]
            for task in self._load_state(c, being_id)["tasks"]:
                for jid, link in (task.get("linked_jobs") or {}).items():
                    source = self._job_source(link.get("source"), jid)
                    if source in ("background_task", "cli_agent"):
                        job = self._native_job(c, being_id, jid, source)
                        if job and job["status"] not in ("queued", "running"):
                            self.finish_native_job(c, int(jid))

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
                active_bg_jobs = self.active_background_jobs_count(being_id, task_id)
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

    def process_owner_message(
        self,
        being_id: str,
        *,
        message_id: int,
        text: str,
        previous_being_message: str = "",
        running_episode: bool = False,
        cancel_job_fn: Any = None,
        channel: str = "creator",
    ) -> dict[str, Any]:
        """Classify, route, and record an owner message with instant receipt metadata.

        Handles:
        - Priority cancel commands (`parse_priority_command`) with honest confirmed/unconfirmed result.
        - Standing guidance saved separately from finite tasks.
        - Amendments routed cleanly across concurrent active tasks (auto-resuming owner-wait tasks).
        - New actionable tasks deduplicated by `creator-message:<id>`.
        - Social chat / praise / acceptance without creating bogus tasks.
        """
        prio = parse_priority_command(text)
        if prio and prio["command"] == "cancel_job":
            jid = prio["job_id"]
            if callable(cancel_job_fn):
                cres = cancel_job_fn(jid) or {}
                confirmed = bool(cres.get("ok"))
            else:
                cres, confirmed = {"ok": False, "error": "cancel_handler_unavailable"}, False
            return {
                "kind": "priority_command",
                "command": "cancel_job",
                "job_id": jid,
                "confirmed": confirmed,
                "detail": cres,
                "ack": (
                    f"Cancelled job `{jid}`."
                    if confirmed
                    else f"Could not confirm cancellation of `{jid}`: {cres.get('error') or 'unknown error'}."
                ),
            }

        intent = classify_task_intent(text, previous_being_message=previous_being_message)
        if intent["kind"] == "standing_guidance":
            gkey = f"owner-msg-{int(message_id)}"
            saved = self.save_guidance(being_id, gkey, text)
            if not saved["ok"]:
                return {"kind": "guidance_error", "ack": "Could not save this guidance."}
            return {
                "kind": "standing_guidance",
                "intent": intent,
                "guidance": saved.get("guidance"),
                "ack": "Saved as standing guidance (will not expire like a finite task).",
            }

        if (previous_being_message.rstrip().endswith("?")
                and re.fullmatch(r"(?:так|ні|yes|no|tak|nie|ok|добре)[.!]?", text.strip(), re.I)):
            pending = [
                task for task in self.list_tasks(being_id)
                if task["status"] == "waiting_external" and _external_event_is_relevant(
                    task, sender="creator", channel=channel, text=previous_being_message, matching_question=True,
                )
            ]
            if len(pending) == 1:
                tid = pending[0]["id"]
                resumed = self.resume_external(being_id, task_id=tid, channel=channel, sender="creator",
                                               text=f"#{tid} {text}", cursor=f"message:{message_id}")
                if resumed:
                    return {"kind": "reply", "task": resumed[0], "ack": f"Resumed task #{tid}."}
        if not intent["is_task"]:
            return {"kind": intent["kind"], "intent": intent, "ack": ""}

        active = self.list_tasks(being_id)
        run_map: dict[str, int] = {}
        for t in active:
            for jid in (t.get("linked_jobs") or {}):
                run_map[str(jid)] = int(t["id"]) if str(jid) not in run_map else 0
        target, score, route_reason = select_best_active_task(
            active,
            text,
            previous_being_message=previous_being_message,
            run_to_task=run_map,
        )
        if route_reason == "unresolved_reference":
            return {"kind": "unresolved_reference", "ack": "No unique active task matches this reference."}
        if target is not None:
            tid = int(target["id"])
            if intent["reason"] == "explicit_task_followup":
                return {"kind": "reference", "task": target, "ack": ""}
            if target.get("status") == "waiting_external":
                self.resume_external(being_id, task_id=tid, sender="creator", channel=channel,
                                     text=text, cursor=f"message:{message_id}")
            self.update_task(being_id, tid, add_step=_clean(text, MAX_ITEM_CHARS))
            updated = self.get_task(being_id, tid)
            return {
                "kind": "addition",
                "route_reason": route_reason,
                "route_score": score,
                "task": updated,
                "ack": f"Added follow-up to active task #{tid}: {updated['title'] if updated else ''}.",
            }

        title = intent.get("derived_title") or _clean(text, MAX_TITLE_CHARS)
        started = self.start_task(
            being_id,
            title,
            spec=text,
            source_ref=f"creator-message:{int(message_id)}",
        )
        if not started.get("ok"):
            return {"kind": "task_error", "ack": "Could not create this task."}
        task = started["task"]
        queued_note = " Queued behind current waking." if running_episode else ""
        return {
            "kind": "new_task",
            "reused_existing": bool(started.get("reused_existing")),
            "task": task,
            "ack": f"Task #{task['id']} accepted: {task['title']}.{queued_note}",
        }

    def recover_historical_task_from_episode(
        self,
        being_id: str,
        episode_id: int,
        *,
        title: str,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Dry-run-by-default recovery of a task spec from an archived episode row.

        Marks honest provenance (`origin='historical_episode_archive'`, `receipt_verified=False`).
        """
        row = self.store.query_one(
            "SELECT id, started_at, ended_at, messages, system_prompt, resume_state FROM episodes WHERE id = ? AND being_id = ? AND status='done' AND trigger!='dream'",
            (int(episode_id), being_id),
        )
        if not row:
            return {"ok": False, "error": "episode_not_found", "episode_id": int(episode_id)}
        resume = json.loads(row["resume_state"] or "{}")
        ids = resume.get("creator_letter_ids", [])
        if ids:
            letters = self.store.query(
                "SELECT content FROM messages WHERE sender_type='creator' AND recipient_type='being' "
                "AND recipient_id=? AND id IN (SELECT value FROM json_each(?)) ORDER BY id",
                (being_id, json.dumps(ids)),
            )
        else:
            # Older archives: time alone cannot distinguish two wakes in the
            # same second. Require the exact letter in an incoming message block.
            candidates = self.store.query(
                "SELECT content FROM messages WHERE sender_type='creator' AND recipient_type='being' "
                "AND recipient_id=? AND read_at BETWEEN ? AND ? ORDER BY id",
                (being_id, row["started_at"], row["ended_at"]),
            )
            turns = json.loads(row["messages"] or "[]")
            inbox = "\n".join(str(m.get("text") or "") for m in turns if isinstance(m, dict) and m.get("role") == "user")
            letters = [m for m in candidates if re.search(
                r"(?m)^- From \*\*Creator\*\* \([^\n]*\):\n  " + re.escape(m["content"]) + r"(?=\n|$)", inbox,
            )]
        raw_text = "\n".join(letter["content"] for letter in letters).strip()[:MAX_SPEC_CHARS]
        if not raw_text and not row["system_prompt"]:
            # Legacy single-message archives predate durable inbox attribution.
            try:
                msgs = json.loads(row["messages"])
            except (TypeError, ValueError):
                msgs = []
            if isinstance(msgs, list) and len(msgs) == 1 and isinstance(msgs[0], dict) and msgs[0].get("role") == "user":
                raw_text = str(msgs[0].get("text") or "").strip()[:MAX_SPEC_CHARS]
        if not raw_text:
            return {"ok": False, "error": "no_archived_creator_message"}
        spec_sha = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()
        source_ref = f"historical-episode:{int(episode_id)}:{spec_sha[:16]}"
        preview = {
            "ok": True,
            "dry_run": not apply,
            "source_ref": source_ref,
            "origin": "historical_episode_archive",
            "receipt_verified": False,
            "spec_sha256": spec_sha,
            "spec_chars": len(raw_text),
            "preview": raw_text,
        }
        if not apply:
            return preview
        started = self.start_task(being_id, title, spec=raw_text, source_ref=source_ref)
        if not started.get("ok"):
            return started
        preview["task"] = started["task"]
        preview["reused_existing"] = bool(started.get("reused_existing"))
        return preview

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
                if t.get("linked_jobs"):
                    lines.append("  Delegated jobs: " + ", ".join(t["linked_jobs"]))
                if t.get("pending_steps"):
                    lines.append("  Pending steps: " + "; ".join(t["pending_steps"][:5]))
                unverified = [cr["text"] for cr in (t.get("criteria") or []) if not cr.get("verified")]
                if unverified:
                    lines.append("  Unverified criteria: " + "; ".join(unverified[:5]))
                if t.get("next_action"):
                    lines.append(f"  Next: {t['next_action']}")
        return "\n".join(lines).strip()
