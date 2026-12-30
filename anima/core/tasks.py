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
    ("gateway_timeout", re.compile(r"\b(?:http\s*504|504\b|gateway[_\s-]+timeout)", re.IGNORECASE)),
    ("bad_gateway", re.compile(r"\b(?:http\s*502|502\b|bad[_\s-]+gateway)", re.IGNORECASE)),
    ("service_unavailable", re.compile(r"\b(?:http\s*503|503\b|service[_\s-]+unavailable|temporarily[_\s-]+unavailable)", re.IGNORECASE)),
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
_EXPLICIT_TASK_REF_RE = re.compile(r"(?<!\w)(?:task|завдання|задача|zadanie)\s*(?:#|№|no\.?\s*)?(\d+)\b", re.IGNORECASE)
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
    r"\b(?:"
    r"(?:immediately\s+|now\s+|urgently\s+)?cancel|stop|abort|kill|"
    r"(?:негайно\s+|терміново\s+)?(?:скасуй|скасуйте|зупини|зупиніть|перерви)|"
    r"(?:natychmiast\s+)?(?:anuluj|zatrzymaj|przerwij)"
    r")\b",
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
    m_stand = _STANDING_GUIDANCE_RE.search(norm)
    has_task_ref = bool(_EXPLICIT_TASK_REF_RE.search(norm) or _EXPLICIT_RUN_REF_RE.search(norm))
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
    action_clauses = [c for c in clauses if _ACTIONABLE_VERB_RE.search(c)]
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
    m_run = _EXPLICIT_RUN_REF_RE.search(norm)
    if m_run and _PRIORITY_CANCEL_RE.search(norm):
        return {
            "command": "cancel_job",
            "job_id": m_run.group(1),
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
    if not active:
        return None, 0.0, "no_active_tasks"
    by_id = {int(t["id"]): t for t in active}
    norm = _normalize_intent_text(text)

    m_tid = _EXPLICIT_TASK_REF_RE.search(norm)
    if m_tid:
        tid = int(m_tid.group(1))
        if tid in by_id:
            return by_id[tid], 1000.0, "explicit_task_id"

    m_run = _EXPLICIT_RUN_REF_RE.search(norm)
    if m_run and run_to_task:
        mapped = run_to_task.get(m_run.group(1))
        if mapped and int(mapped) in by_id:
            return by_id[int(mapped)], 900.0, "explicit_run_id"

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
        overlap = len(msg_tokens & t_tokens)
        prev_overlap = len(prev_tokens & t_tokens) if prev_tokens else 0
        wait = t.get("external_wait") or {}
        waiting_on_owner = (
            t.get("status") == "waiting_external"
            and str(wait.get("channel") or "").casefold() in ("creator", "owner", "telegram", "web", "")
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
    if not sample or _NON_INFRA_RE.search(sample):
        return ""
    for code, pat in _INFRA_ERROR_PATTERNS:
        if pat.search(sample):
            return code
    return ""


def _tasks_key(being_id: str) -> str:
    return f"task_continuity:tasks:{being_id}"


def _guidance_key(being_id: str) -> str:
    return f"task_continuity:guidance:{being_id}"


def _external_event_is_relevant(
    task: dict[str, Any],
    *,
    sender: str = "",
    text: str = "",
    channel: str = "",
    being_name: str = "",
) -> bool:
    """Return True if an incoming external event plausibly answers this parked wait."""
    wait = task.get("external_wait") or {}
    if not wait:
        return False
    expected_channel = str(wait.get("channel") or "").strip().casefold()
    actual_channel = str(channel or "").strip().casefold()
    if expected_channel and actual_channel and expected_channel != actual_channel:
        return False
    expected_sender = str(wait.get("waiting_for") or "").strip().casefold()
    actual_sender = str(sender or "").strip().casefold()
    if expected_sender and actual_sender and expected_sender not in actual_sender and actual_sender not in expected_sender:
        return False
    body = str(text or "").strip()
    if not body:
        return True
    # Direct mention of the resident or explicit task reference always counts.
    low = body.casefold()
    tid = int(task.get("id") or 0)
    if tid and re.search(rf"(?<!\w)(?:task\s*#?|#){tid}(?!\w)", low):
        return True
    bname = being_name.strip().casefold()
    if bname and len(bname) >= 2 and bname in low:
        return True
    # Check topical overlap against the wait topic, pending questions, and title.
    ref_parts = [str(wait.get("topic") or ""), str(task.get("title") or "")]
    ref_parts.extend(str(q) for q in (wait.get("questions") or []))
    ref_tokens = _tokens(" ".join(ref_parts))
    if not ref_tokens:
        return True
    return bool(_tokens(body) & ref_tokens)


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

    def check_or_record(self, key: str, payload: Any, *, response: Any = None) -> dict[str, Any]:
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

    def active_background_jobs_count(self, being_id: str) -> int:
        row = self.store.query_one(
            "SELECT COUNT(*) AS n FROM background_tasks WHERE being_id = ? AND status IN ('queued', 'running')",
            (being_id,),
        )
        bg = int(row["n"]) if row else 0
        linked = sum(len(t.get("linked_jobs") or {}) for t in self.list_tasks(being_id))
        return bg + linked

    # ---- Delegated job linkage & quiet technical notification policy ----

    def link_background_job(
        self,
        being_id: str,
        task_id: int,
        job_id: str,
        *,
        source: str = "background_task",
        label: str = "",
    ) -> dict[str, Any]:
        jid = _clean(job_id, 120)
        if not jid:
            return {"ok": False, "error": "job_id_required"}
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            linked = dict(task.get("linked_jobs") or {})
            linked[jid] = {
                "job_id": jid,
                "source": _clean(source, 40) or "background_task",
                "label": _clean(label, 120),
                "linked_at": utc_now(),
            }
            task["linked_jobs"] = linked
            task["updated_at"] = utc_now()
            self._save_state(c, being_id, state)
        return {"ok": True, "task": dict(task), "linked_job": linked[jid]}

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
        """Atomically unlink a finished delegated job and resume its exact parent task.

        Defaults to `emit_owner_notice=False` so routine background tool completions
        stay in structured events/UI and wake the being without spamming the owner.
        """
        jid = _clean(job_id, 120)
        term_status = _clean(status, 40).casefold() or "completed"
        resumed_tasks: list[dict[str, Any]] = []
        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            now = utc_now()
            for task in state["tasks"]:
                linked = dict(task.get("linked_jobs") or {})
                if jid not in linked:
                    continue
                linked.pop(jid, None)
                task["linked_jobs"] = linked
                if task.get("status") not in TERMINAL_TASK_STATUSES:
                    task["status"] = "in_progress"
                    task["continuation_attempts"] = 0
                    task["blocked_reason"] = ""
                    task["infra_block"] = None
                    note = _clean(summary or f"Delegated {source} job {jid} finished ({term_status}).", MAX_ITEM_CHARS)
                    task["notes"] = (task.get("notes") or [])[-9:] + [note]
                    task["next_action"] = f"Process result of {jid} ({term_status}) and continue task."
                    task["updated_at"] = now
                    resumed_tasks.append(dict(task))
            if resumed_tasks:
                self._save_state(c, being_id, state)
        return {
            "ok": True,
            "job_id": jid,
            "status": term_status,
            "emit_owner_notice": bool(emit_owner_notice),
            "resumed_tasks": resumed_tasks,
        }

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
            made_progress = False
            if add_step:
                step = _clean(add_step)
                if step and all(s.casefold() != step.casefold() for s in task["pending_steps"]):
                    task["pending_steps"].append(step)
            if complete_step:
                needle = _clean(complete_step)
                needle_low = needle.casefold()
                remaining: list[str] = []
                matched = ""
                for s in task["pending_steps"]:
                    if not matched and (s.casefold() == needle_low or needle_low in s.casefold()):
                        matched = s
                    else:
                        remaining.append(s)
                task["pending_steps"] = remaining
                done_label = matched or needle
                if done_label and all(s.casefold() != done_label.casefold() for s in task["completed_steps"]):
                    task["completed_steps"].append(done_label)
                made_progress = True
            if add_criterion:
                ctext = _clean(add_criterion)
                if ctext and all(str(cr.get("text") or "").casefold() != ctext.casefold() for cr in task["criteria"]):
                    task["criteria"].append({"text": ctext, "verified": False})
            if verify_criterion:
                needle = _clean(verify_criterion).casefold()
                for cr in task["criteria"]:
                    if str(cr.get("text") or "").casefold() == needle or needle in str(cr.get("text") or "").casefold():
                        if not cr.get("verified"):
                            cr["verified"] = True
                            made_progress = True
            if next_action is not None:
                task["next_action"] = _clean(next_action)
            if note:
                nt = _clean(note)
                if nt:
                    task["notes"] = (task.get("notes") or [])[-9:] + [nt]
            if made_progress:
                task["continuation_attempts"] = 0
                if task.get("status") == "infra_paused":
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
            if next_action:
                task["next_action"] = _clean(next_action)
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

        Priority:
        1. `infra_block=(tool, code)` -> `infra_paused` (preserves attempts).
        2. Already `waiting_external`, `infra_paused`, or terminal -> untouched.
        3. Running `background_tasks` -> preserve attempts while waiting.
        4. `made_progress=True` -> reset `continuation_attempts = 0`.
        5. Otherwise increment attempts; block only when exceeding `max_continuations`.
        """
        if active_bg_jobs is None:
            active_bg_jobs = self.active_background_jobs_count(being_id)
        if infra_block and infra_block[1]:
            return self.pause_infra(being_id, task_id, tool_name=infra_block[0], error_code=infra_block[1])

        with self.store.tx() as c:
            state = self._load_state(c, being_id)
            task = self._find(state, task_id)
            if not task:
                return {"ok": False, "error": "task_not_found", "task_id": int(task_id)}
            if task["status"] != "in_progress":
                return {"ok": True, "unchanged": True, "status": task["status"], "task": dict(task)}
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
            return {
                "kind": "standing_guidance",
                "intent": intent,
                "guidance": saved.get("guidance"),
                "ack": "Saved as standing guidance (will not expire like a finite task).",
            }

        if not intent["is_task"]:
            return {"kind": intent["kind"], "intent": intent, "ack": ""}

        active = self.list_tasks(being_id)
        run_map: dict[str, int] = {}
        for t in active:
            for jid in (t.get("linked_jobs") or {}):
                run_map[str(jid)] = int(t["id"])
        target, score, route_reason = select_best_active_task(
            active,
            text,
            previous_being_message=previous_being_message,
            run_to_task=run_map,
        )
        if target is not None and route_reason != "explicit_new_task":
            tid = int(target["id"])
            if target.get("status") == "waiting_external":
                self.resume_task(being_id, tid, next_action="Owner follow-up received; incorporate and continue.")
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
            "SELECT id, started_at, summary, messages FROM episodes WHERE id = ? AND being_id = ?",
            (int(episode_id), being_id),
        )
        if not row:
            return {"ok": False, "error": "episode_not_found", "episode_id": int(episode_id)}
        try:
            msgs = json.loads(row.get("messages") or "[]")
        except (TypeError, json.JSONDecodeError):
            msgs = []
        raw_text = "\n".join(
            str(m.get("text") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"
        )[:MAX_SPEC_CHARS]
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
        }
        if not apply:
            return preview
        started = self.start_task(being_id, title, spec=raw_text, source_ref=source_ref)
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
                if t.get("status") == "waiting_external":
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
