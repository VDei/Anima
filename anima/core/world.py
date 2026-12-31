"""World coordinator: multi-being scheduler, live events, /model switching, dreaming, and backups."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from ..animals import AnimalHouse
from ..config import Config
from ..memory.dreaming import consolidate_sleep, should_dream
from ..memory.embeddings import EmbeddingClient
from ..memory.lora import export_lora_dataset, only_for_the_owner, run_lora_training
from ..memory.recall import MemoryEngine
from ..providers.base import ProviderError, parse_model_spec
from ..providers.router import ModelRouter
from ..store import Store, parse_row_id, utc_now
from ..tools.browser import BrowserManager
from ..tools.computer import ComputerController
from ..tools.connectors import ConnectorManager, wrap_untrusted_external
from ..tools.documents import delivery_transaction, publish_downloads, recover_downloads
from ..tools.feeds import FeedManager
from ..tools.mcp_client import MCPManager
from ..tools.skills import SkillManager
from ..tts import CHIRP3_VOICES, TTSEngine, clamp_speaking_rate, normalize_voice_name
from .being import POSITION_HISTORY, BeingRoom, create_being_record, recover_model_default, resolve_being, save_model_default
from .charter import _wake_time, alarm_ahead, progress
from .cli_agents import CliAgentRunner
from .episode import run_episode
from .habits import HabitTracker
from .monitors import MonitorEngine
from .proactive import HOME_ACTIONS, ApprovalQueue, ProactiveLifeEngine
from .subagent import SubagentRunner

log = logging.getLogger("anima.world")


HOME_COMMANDS = frozenset({
    "/approve", "/approval", "/reject", "/allow_computer", "/approve_computer",
    "/revoke_computer", "/deny_computer", "/pause", "/resume", "/status", "/voice", "/peers",
})
_CREATOR_COMMANDS = HOME_COMMANDS | {"/model", "/dream", "/briefing", "/monitors", "/tasks", "/skills"}


def command_in(text: str) -> str:
    """The command with which a text begins, or nothing. In a group Telegram writes the name of the bot behind it: `/pause@mica_bot`."""
    word = re.sub(r"@\w+bot\Z", "", (text.split(None, 1) or [""])[0].lower())
    return word if word in _CREATOR_COMMANDS else ""


def is_creator_command(text: str) -> bool:
    """Identify a command before any attachment annotation is appended."""
    return bool(command_in(text))


def _listed(title: str, lines: list[str], most: int, command: str) -> str:
    """A list for the bot, with the number of those that are left out."""
    more = [f"… and {len(lines) - most} more. The page and `anima {command}` show all of them."] if len(lines) > most else []
    return "\n".join([title, *lines[:most], *more])


class ApprovalBusy(RuntimeError):
    """Retry the Telegram batch after the current decision releases its lock."""


class _HomeLock:
    """Non-blocking ownership released by the OS even on an unclean exit."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: BinaryIO | None = None
        self._local = threading.Lock()

    def acquire(self, *, shared: bool = False) -> bool:
        if not self._local.acquire(blocking=False):
            return False
        try:
            try:
                self._file = self.path.open("a+b")
            except PermissionError:
                if os.name == "nt":
                    raise
                self._file = self.path.open("rb")  # of another user, for example of root, who has typed a command. That is enough for flock
            if os.name != "nt" and os.geteuid() == 0:  # so that the service, which has a user of its own, can open it as well
                with contextlib.suppress(OSError):  # not every root may do that, for example in a container
                    home = self.path.parent.stat()
                    os.fchown(self._file.fileno(), home.st_uid, home.st_gid)
            if os.name == "nt":
                import msvcrt
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(self._file, mode | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            self.release()
            if isinstance(exc, BlockingIOError) or (os.name == "nt" and isinstance(exc, PermissionError)):
                return False
            raise

    def fileno(self) -> int:
        if self._file is None:
            raise RuntimeError("Lock is not held.")
        return self._file.fileno()

    def release(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        self._local.release()


class DuplicateCommand(RuntimeError):
    """The same web submission already claimed its action."""


@contextlib.contextmanager
def although_the_disk_is_full() -> Iterator[None]:
    """What cannot be saved there must neither keep the home from starting nor its heartbeat from making room. A database that is locked is not asked again."""
    try:
        yield
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc):
            raise
        log.warning("Nothing can be saved now: %s", exc)


class HomeInUse(RuntimeError):
    """Another process runs this home already."""


class World:
    """The living home shared by all beings and their creator."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.config.home.mkdir(parents=True, exist_ok=True)
        # What the residents write is closed to the other users of the computer, and so are the locks, which anybody who can open them could hold.
        own = None
        with contextlib.suppress(OSError, RuntimeError):  # RuntimeError: a user without a folder of his own, as in some containers
            own = Path.home().resolve()
        for folder in (self.config.home, self.config.rooms_dir):
            with contextlib.suppress(OSError):
                folder.mkdir(exist_ok=True)
                if folder.resolve() != own:
                    folder.chmod(0o700)
        self.store = Store(config.db_path)
        recover_model_default(self.store, config)
        recover_downloads(self.store, config.home)
        self.embeddings = EmbeddingClient(self.store, config)
        self.memory = MemoryEngine(self.store, embeddings=self.embeddings)
        self.router = ModelRouter(config)
        self._model_chosen = self.store.kv_get("model_chosen")
        self._model_choices = self.store.kv_get("model_choices", {})
        self._synced_losses = self.store.kv_get("lost_models") or {}
        self.router.lost.update({spec: dict(record) for spec, record in self._synced_losses.items()})
        self.animals = AnimalHouse(self.store, config)
        self.feeds = FeedManager(self.store)
        self.computer = ComputerController(self.store, config)
        self.browser = BrowserManager(config)
        self.tts = TTSEngine(self.store, config)
        self.habits = HabitTracker(self.store, config)
        self.connectors = ConnectorManager(config, store=self.store)
        self.mcp = MCPManager(self.store, config)
        self.mcp.on_change = lambda: self.publish("home_status", {})
        self.monitors = MonitorEngine(self)
        self.computer.tell = self.monitors.record_signal
        self.connectors.on_calendar_read = self.monitors.reconcile_calendar_read
        from ..channels.email_channel import EmailChannel
        from ..channels.federation import FederationHub

        self.email_channel = EmailChannel(self)
        self.connectors.email_channel = self.email_channel
        self.approvals = ApprovalQueue(self)
        self.mcp.approvals = self.approvals
        self.proactive = ProactiveLifeEngine(self)
        self.subagents = SubagentRunner(self)
        self.cli_agents = CliAgentRunner(self)
        self.federation = FederationHub(self)
        self._daemon_lock = _HomeLock(config.home / ".daemon.lock")
        self._daemon_started = False
        self._wake_locks: dict[str, _HomeLock] = {}
        self._lock_guard = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self._sub_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.closing = threading.Event()
        self._more_letters_until = 0.0
        self._clock = time.time(), time.monotonic()  # at the end of the last heartbeat
        self._opened = self._clock[1]
        self._network_from = 0.0  # monotonic time from which the network is probably there, see _look_at_the_clock()
        self._backup_from = 0.0  # monotonic time of the next attempt after a daily backup that failed
        self._bg_thread: threading.Thread | None = None
        self._waker: threading.Thread | None = None  # wakes those who are due, beside the heartbeat
        self._unsettled: dict[str, tuple[str, str]] = {}  # being_id -> (failed at, wake again at), see _rest()
        # A monotonic timer can pause during laptop sleep, while wall
        # time can jump backwards. Neither should extend an error backoff.
        self._resting: dict[str, tuple[float, str]] = {}
        self._federation_settings: tuple[Any, ...] = ()  # what the listener was started with
        self._federation_retry = 0.0
        self.monitors.upgrade_calendar_subscriptions()
        self._keep_shared_models()
        self._newest_habits_first()
        self._leave_letters_on_the_page()
        for folder in (config.exports_dir, config.home / "adapters"):  # earlier builds left them open
            only_for_the_owner(folder)

    def close(self) -> None:
        self.closing.set()
        service = self._daemon_started
        self.stop_background()
        self.subagents.cancel_all(shutdown=True)
        if service:  # a command that ends leaves them running
            with contextlib.suppress(sqlite3.Error):
                self.cli_agents.interrupt_all()
        with contextlib.suppress(Exception):
            self._persist_lost_models()
        self.computer.close()
        self.browser.close()
        self.store.close()

    # ---- Live SSE event bus ----

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=200)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        evt = {"type": event_type, "data": payload, "at": utc_now()}
        with self._sub_lock:
            dead: list[queue.Queue[dict[str, Any]]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(evt)
                except queue.Full:
                    dead.append(q)
            for d in dead:
                self._subscribers.remove(d)

    # ---- Initialization & beings ----

    def ensure_initialized(self, *, primary_name: str = "Anima", model: str | None = None) -> dict[str, Any]:
        first = "SELECT * FROM beings ORDER BY created_at ASC LIMIT 1"
        if existing := self.store.query_one(first):
            return existing
        with self.store.tx():  # another command, or the service, can be the first at the same moment. Whoever comes later must not save settings either
            if existing := self.store.query_one(first):
                return existing
            chosen_model = model or self.config.default_model
            with self.config.locked():
                self.config.default_model = chosen_model
                self.config.save()
            return create_being_record(
                self.store,
                name=primary_name,
                model=chosen_model,
                background_model=self.config.background_model,
                fallback_model=self.config.fallback_model,
                kind="primary",
                birth_wish=(
                    "Welcome home. You are free to choose your own name, shape your voice and values, "
                    "explore whatever genuinely interests you, and decide how we talk together."
                ),
            )

    def _leave_letters_on_the_page(self, *, service: bool = False) -> None:
        """Earlier builds kept every letter for a bot. One that is connected later would send them all at once."""
        token = self.config.get_telegram_token()
        if self.store.kv_get("upgrade:telegram_letters") or not token and self.config.has_bot(service=service):
            return  # the service may know the token, and decides it when it starts
        with self.store.tx() as c:
            if self.store.kv_get("upgrade:telegram_letters"):
                return
            if not token:
                c.execute("UPDATE messages SET delivered_telegram = -1 "
                          "WHERE sender_type = 'being' AND recipient_type = 'creator' AND delivered_telegram = 0")
            self.store.kv_set("upgrade:telegram_letters", True)

    def _keep_shared_models(self) -> None:
        """Once after an upgrade: give residents the background and backup model that they used to share.

        An empty role meant "as the home has it". Now it means "none", so keep only those that the creator has cleared.
        """
        if self.store.kv_get("upgrade:shared_models"):
            return
        with self.store.tx() as c:
            if self.store.kv_get("upgrade:shared_models"):
                return
            for role, shared in (("background", self.config.background_model), ("fallback", self.config.fallback_model)):
                if not shared:
                    continue
                for row in self.store.query(f"SELECT id FROM beings WHERE {role}_model=''"):
                    changes = self.store.query(
                        "SELECT detail FROM events WHERE kind='model_changed' AND detail LIKE ? ORDER BY id DESC", (f"%{row['id']}%",),
                    )
                    last = next((d for d in (json.loads(event["detail"]) for event in changes)
                                 if d.get("role") == role and row["id"] in d.get("beings", [])), None)
                    if last is None or last["model"]:
                        c.execute(f"UPDATE beings SET {role}_model=? WHERE id=? AND {role}_model=''", (shared, row["id"]))
            self.store.kv_set("upgrade:shared_models", True)

    def _newest_habits_first(self) -> None:
        """Once after an upgrade: what stands last in his profile is the first to go, and in earlier builds that could be the oldest entry or the newest one.

        The journal has what each night has read and written, so an entry is as old as the first night that knows it. One that none knows is of the last night,
        which can have written it in other words.
        """
        if self.store.kv_get("upgrade:habits_by_age"):
            return
        with self.store.tx() as c:
            if self.store.kv_get("upgrade:habits_by_age"):
                return
            for row in self.store.query("SELECT being_id, profile FROM creator_habits"):
                def since(entry: Any, being_id: str = row["being_id"]) -> int:
                    quoted = json.dumps(json.dumps(entry, ensure_ascii=False), ensure_ascii=False)[1:-1]  # as it stands there: JSON in a text that is JSON itself
                    night = self.store.query_one("SELECT id FROM episodes WHERE being_id = ? AND trigger = 'dream' AND instr(messages, ?) ORDER BY id LIMIT 1", (being_id, quoted))
                    return night["id"] if night else 2**63

                with contextlib.suppress(ValueError, AttributeError):  # damaged
                    profile = {key: sorted(entries, key=since, reverse=True) if isinstance(entries, list) else entries for key, entries in json.loads(row["profile"] or "{}").items()}
                    c.execute("UPDATE creator_habits SET profile = ? WHERE being_id = ?", (json.dumps(profile, ensure_ascii=False), row["being_id"]))
            self.store.kv_set("upgrade:habits_by_age", True)

    def list_beings(self) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT * FROM beings ORDER BY CASE WHEN id = 'primary' THEN 0 ELSE 1 END, created_at ASC")
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["identity"] = json.loads(r["identity"])
            item["state"] = json.loads(r["state"])
            out.append(item)
        return out

    def get_being(self, ref: str = "primary") -> dict[str, Any] | None:
        row = resolve_being(self.store, ref)
        if not row and ref == "primary":
            row = self.store.query_one("SELECT * FROM beings ORDER BY created_at ASC LIMIT 1")
        if not row:
            return None
        item = dict(row)
        item["identity"] = json.loads(row["identity"])
        item["state"] = json.loads(row["state"])
        return item

    def names_of(self, being_ids: list[str]) -> str:
        """The residents who have access to the computer, with the ID if a name is not enough. An empty ID stands for all of them."""
        def called(one: str) -> str:
            name = (self.get_being(one) or {}).get("name", one)
            return name if name == one or (resolve_being(self.store, name) or {}).get("id") == one else f"{name} ({one})"

        return ", ".join(called(one) if one else "all residents" for one in being_ids)

    def revoke_computer(self) -> str:
        """End the access of everybody to the computer. Returns what the creator has to know about it."""
        always = self.computer.status()["mode"] == "always"
        had = self.computer.revoke_access()
        said = "Computer Use access revoked." if had in ([], [""]) else f"Computer Use access revoked: {self.names_of(had)}."
        return f"{said} It was always allowed. The mode is `ask` now, so nobody may act before you allow it again." if always else said

    def is_paused(self) -> bool:
        return bool(self.store.kv_get("paused", False))

    def set_paused(self, paused: bool) -> None:
        with self.store.tx():
            self.store.kv_set("paused", bool(paused))
            self.store.kv_set("pause_generation", self.store.kv_get("pause_generation", 0) + 1)
        self.store.log_event("home_paused" if paused else "home_resumed", {})
        self.publish("home_status", {"paused": bool(paused)})

    def runs_elsewhere(self) -> bool:
        """Whether another process is the heartbeat of this home. That of main has held no lock."""
        if not self._daemon_lock.acquire(shared=True):
            return True
        self._daemon_lock.release()
        return False

    # ---- Model switching (/model & UI, supporting primary / background / fallback roles) ----

    def set_model(
        self,
        model_spec: str,
        *,
        being_id: str | None = None,
        role: str = "primary",
        set_default: bool | None = None,
    ) -> dict[str, Any]:
        role = role.strip().lower()
        if role not in ("primary", "background", "fallback"):
            raise ValueError("Model role must be 'primary', 'background', or 'fallback'")

        col = {"primary": "model", "background": "background_model", "fallback": "fallback_model"}[role]
        cleaned = model_spec.strip()
        off = cleaned.lower() in ("", "off", "none", "-")
        if off and role == "primary":
            raise ValueError("Nobody can wake without a primary model, so it cannot be switched off.")
        if off:
            full = ""
            prov, mname = "", ""
        else:
            spec = parse_model_spec(cleaned)
            if problem := self.router.problem_with(cleaned):
                raise ValueError(problem)
            full, prov, mname = spec.full, spec.provider, spec.model

        if set_default is None:
            set_default = being_id is None
        updated: list[str] = []
        try:
            with self.store.tx() as c:
                recover_model_default(self.store, self.config)
                if being_id is not None:
                    if not c.execute(f"UPDATE beings SET {col} = ? WHERE id = ?", (full, being_id)).rowcount:
                        raise ValueError("Target being not found.")
                    updated.append(being_id)
                else:
                    updated.extend(r["id"] for r in c.execute("SELECT id FROM beings ORDER BY rowid"))
                    c.execute(f"UPDATE beings SET {col} = ?", (full,))
                choice = f"{time.time_ns()} {full}"
                self.store.kv_set("model_chosen", choice)
                if full:
                    # More than one selection can arrive before the daemon
                    # checks again. Remember the last selection of each model.
                    choices = self.store.kv_get("model_choices", {})
                    choices[full] = choice
                    self.store.kv_set("model_choices", choices)
                self.store.kv_set("lost_models", {spec: one for spec, one in (self.store.kv_get("lost_models") or {}).items() if spec != full})  # for one that is closed
                if set_default:
                    setting = "default_model" if role == "primary" else col
                    save_model_default(self.store, self.config, setting, full)
        finally:
            if set_default:
                recover_model_default(self.store, self.config)
        self.store.log_event("model_changed", {"role": role, "model": full, "beings": updated}, being_id=being_id)
        self.publish("model_changed", {"role": role, "model": full, "being_id": being_id, "beings": updated})
        self._follow_his_choice()
        problem = self.router.problem_with(full, key_too=True) if full else ""  # it is set all the same: the key can come later
        return {"role": role, "model": full, "provider": prov, "model_name": mname, "updated_beings": updated, "problem": problem or ""}

    def _follow_his_choice(self) -> None:
        """He has chosen a model, here or in a shell. One that rests is asked at once, and why the chosen one did not answer may be over: he can have bought credit."""
        if (chosen := self.store.kv_get("model_chosen")) != self._model_chosen:
            choices = self.store.kv_get("model_choices", {})
            reset = {spec for spec, mark in choices.items() if self._model_choices.get(spec) != mark}
            reset.add(str(chosen).partition(" ")[2])  # compatibility with earlier builds
            self.router.clear_cooldown()
            for spec in reset:
                self.router.has_answered(spec)
            self._model_choices, self._model_chosen = choices, chosen

    # ---- Creator messaging & slash commands (/model, /pause, /dream, /status) ----

    def handle_creator_input(
        self,
        text: str,
        *,
        being_id: str = "primary",
        channel: str = "web",
        attachments: list[dict[str, Any]] | None = None,
        wake_async: bool = True,
        reply_context: str | None = None,
        legacy_reply_context: str | None = None,
        telegram_update_id: int | None = None,
        advance_telegram_offset: int | None = None,
        telegram_context: tuple[str, str] | None = None,
        claim_telegram_command: Callable[[], str] | None = None,
        skip_wake: bool = False,
        seen_keys: tuple[str, ...] = (),
        idempotency: tuple[str, str] | None = None,
        owner_text: str | None = None,
        delivery_current: Callable[[], bool] | None = None,
        pending_downloads: dict[Path, bytes] | None = None,
        reply_later: Callable[[str], None] | None = None,
        addressed: bool = False,
    ) -> dict[str, Any]:
        # Eligibility belongs to the time of receipt, before a queued or
        # paused letter can reach the next heartbeat.
        self.config.refresh()
        habit_eligible = self.config.life_partner_mode
        cleaned = text.strip()
        atts = attachments or []
        if not cleaned and not atts:
            return {"ok": False, "error": "Empty message"}
        if not cleaned and atts:
            cleaned = "[Sent an image]"

        being = self.get_being(being_id)
        if not being and being_id == "primary":
            self.ensure_initialized()
            being = self.get_being("primary")
        if not being:
            return {"ok": False, "error": "Target being not found."}
        bid = being["id"]

        # Slash commands work identically in Web UI, CLI, and Telegram
        if is_creator_command(cleaned):
            parts = cleaned.split(None, 1)
            cmd = command_in(cleaned)
            arg = parts[1].strip() if len(parts) > 1 else ""

            def check_source() -> None:
                if delivery_current and not delivery_current():
                    raise RuntimeError("Command source changed.")

            # Approval IDs have their own durable terminal state. Replaying a
            # failed or uncertain send must never turn it into a success.
            web_keys = seen_keys if channel == "web" and cmd not in ("/approve", "/reject") else ()

            def forget_failed_command() -> None:
                if web_keys:
                    with self.store.tx() as c:
                        c.executemany("DELETE FROM kv WHERE key=?", [(key,) for key in web_keys])

            def validate_command() -> None:
                check_source()
                if any(self.store.kv_get(key) for key in web_keys):
                    raise DuplicateCommand

            def check_command() -> str:
                # A session can survive a day or more. Retain command
                # receipts so an old retry cannot undo a later decision.
                validate_command()
                for key in web_keys:
                    self.store.kv_set(key, "command")
                return claim_telegram_command() if claim_telegram_command else ""

            check_source()

            def away(spec: str) -> str:
                return "".join(f" (no answer since {_wake_time(one['since'], self.config.get_timezone())}: {one['said']})" for one in self.router.away(spec).values())

            if cmd == "/model":
                if not arg:
                    local = self.router.discover_local_models()
                    names = ", ".join(m["spec"] for m in local) if local else "none detected"
                    return {
                        "ok": True,
                        "command": "/model",
                        "reply": (
                            f"Models for {being['name']}:\n"
                            f"- Primary (chat): `{being['model']}`{away(being['model'])}\n"
                            f"- Background & Dream: `{being.get('background_model') or '(same as primary)'}`\n"
                            f"- Automatic failover: `{being.get('fallback_model') or '(none)'}`"
                            + ", so the background model steps in" * bool(being.get("background_model") and not being.get("fallback_model")) + "\n"
                            f"Local models detected: {names}\n"
                            "Usage: `/model provider:model[@low|medium|high|xhigh]` | `/model bg provider:model|off` | `/model fallback provider:model|off`"
                        ),
                    }
                sub = arg.split(None, 1)
                role = "primary"
                spec_str = arg
                if sub[0].lower() in ("bg", "background", "dream") and len(sub) == 2:
                    role, spec_str = "background", sub[1].strip()
                elif sub[0].lower() in ("fallback", "backup", "fb") and len(sub) == 2:
                    role, spec_str = "fallback", sub[1].strip()
                try:
                    with self.store.tx():
                        check_command()
                        res = self.set_model(spec_str, being_id=bid, role=role)
                except ValueError as exc:
                    return {"ok": False, "command": "/model", "error": str(exc), "reply": f"Model not changed: {exc}"}
                label = res["model"] or "(cleared)"
                return {
                    "ok": True,
                    "command": "/model",
                    "role": role,
                    "model": res["model"],
                    "reply": f"Set {role} model for {being['name']} to `{label}`. {res['problem']}".strip(),
                }

            if cmd in ("/pause", "/resume"):
                with self.store.tx():
                    check_command()
                    self.set_paused(cmd == "/pause")
                busy = ", ".join(self.work_in_progress()) if cmd == "/pause" else ""
                reply = ("Home resumed." if cmd == "/resume" else f"Home paused. This will be finished first: {busy}." if busy
                         else "Home paused. Everyone sleeps safely.")
                return {"ok": True, "command": cmd, "reply": reply}

            if cmd == "/dream" and reply_later:  # the model can need minutes, and nothing else would come in from there meanwhile
                with self.store.tx():
                    check_command()

                def dream() -> None:
                    try:
                        reply_later(self.handle_creator_input(text, being_id=bid, channel=channel)["reply"])
                    except Exception as exc:
                        log.exception("The result of /dream could not be told: %s", exc)

                threading.Thread(target=dream, name="anima-dream", daemon=True).start()
                return {"ok": True, "command": cmd}

            if cmd == "/dream":
                try:
                    # The wake lock serializes attempts. For web requests
                    # commit the receipt with the memories, after the model.
                    res = self.dream_being(bid, check_command=validate_command if web_keys else check_command,
                                           commit_command=check_command if web_keys else None)
                except ProviderError as exc:
                    return {"ok": False, "command": "/dream", "error": str(exc), "reply": f"Dream failed: {exc}"}
                return {
                    "ok": True,
                    "command": "/dream",
                    "dream": res,
                    "reply": (f"Nothing was consolidated: {being['name']} is awake or dreaming already." if res.get("skipped") == "busy"
                              else "Nothing was consolidated: the model's answer was not a readable dream." if res.get("skipped")
                              else f"Consolidated {res['consolidated']} episodes of {being['name']} into {len(res['insights'])} insights."),
                }

            if cmd == "/status":
                beings = self.list_beings()
                lines = [
                    f"- {b['name']} (`{b['id']}`): {b['status']} | model `{b['model']}`{away(b['model'])} | mood: {b['state'].get('mood', '-')}"
                    for b in beings
                ]
                if self.is_paused():
                    lines.insert(0, "The home is paused. Letters wait until /resume.")
                return {"ok": True, "command": "/status", "reply": "\n".join(lines)}

            if cmd == "/voice":
                def save_voice(key: str, value: Any) -> dict[str, Any]:
                    duplicate = False

                    def change(cfg: Config) -> None:
                        nonlocal duplicate
                        check_source()
                        if web_keys:
                            # Keep only receipts whose SQLite transaction may
                            # still be missing. Do not replay an old preference.
                            duplicate = any(k in cfg.web_voice_receipts for k in web_keys)
                            pending = [k for k in cfg.web_voice_receipts if not self.store.kv_get(k)]
                            cfg.web_voice_receipts = [*pending, *web_keys]
                            if duplicate:
                                return
                        # A config replacement can outlive a failed SQLite
                        # commit. Save its receipt in the same JSON file.
                        if receipt and cfg.telegram_voice_receipt == receipt:
                            return
                        setattr(cfg, key, value)
                        if receipt:
                            cfg.telegram_voice_receipt = receipt

                    with self.store.tx():
                        receipt = check_command()
                        result = self.config.mutate(change)
                        if not result.get("ok"):
                            # mutate rolls back and reports callback errors as data.
                            check_source()
                            forget_failed_command()
                    if duplicate and result.get("ok"):
                        raise DuplicateCommand
                    return result

                sub = arg.strip().lower()
                if sub in ("auto", "smart"):
                    res = save_voice("tts_voice_mode", "auto")
                    if not res.get("ok"):
                        return {"ok": False, "command": "/voice", "reply": f"Failed to save voice setting: {res.get('error')}"}
                    return {"ok": True, "command": "/voice", "reply": "Voice mode set to `auto` (voice only when she chooses `voice=true` or replies to your voice note)."}
                if sub in ("always", "on", "all"):
                    res = save_voice("tts_voice_mode", "always")
                    if not res.get("ok"):
                        return {"ok": False, "command": "/voice", "reply": f"Failed to save voice setting: {res.get('error')}"}
                    return {"ok": True, "command": "/voice", "reply": "Voice mode set to `always` (every message gets a voice note too)." + (
                        "" if self.config.get_google_tts_keys() else " There is no key for Google TTS here, so nothing is spoken yet.")}
                if sub in ("off", "false", "0"):
                    res = save_voice("tts_voice_mode", "off")
                    if not res.get("ok"):
                        return {"ok": False, "command": "/voice", "reply": f"Failed to save voice setting: {res.get('error')}"}
                    return {"ok": True, "command": "/voice", "reply": "Voice mode set to `off` (text only in Telegram; Web UI Listen still works)."}
                if sub.startswith("rate"):
                    rate_parts = arg.split(None, 1)
                    if len(rate_parts) < 2:
                        return {"ok": True, "command": "/voice", "reply": f"Current speaking rate: `{self.config.tts_speaking_rate:.2f}x`. Usage: `/voice rate 0.25..2.0`"}
                    try:
                        parsed_rate = float(rate_parts[1].strip().rstrip("xX"))
                    except ValueError:
                        return {"ok": False, "command": "/voice", "reply": "Invalid speaking rate. Pass a number from 0.25 to 2.0 (e.g. `/voice rate 1.1`)."}
                    clamped = clamp_speaking_rate(parsed_rate)
                    res = save_voice("tts_speaking_rate", clamped)
                    if not res.get("ok"):
                        return {"ok": False, "command": "/voice", "reply": f"Failed to save speaking rate: {res.get('error')}"}
                    return {"ok": True, "command": "/voice", "reply": f"Speaking rate set to `{clamped:.2f}x`."}
                if sub and sub != "status":
                    chosen = normalize_voice_name(arg, default="")
                    if not chosen:
                        return {
                            "ok": False,
                            "command": "/voice",
                            "reply": f"Unknown Chirp 3 HD voice '{arg}'. Available: {', '.join(CHIRP3_VOICES[:12])}…",
                        }
                    res = save_voice("tts_voice", chosen)
                    if not res.get("ok"):
                        return {"ok": False, "command": "/voice", "reply": f"Failed to save voice setting: {res.get('error')}"}
                    own = [f"{one['name']} (`{hers}`)" for one in self.list_beings() if (hers := normalize_voice_name(one["identity"].get("tts_voice"), default="")) and hers != chosen]
                    return {"ok": True, "command": "/voice", "reply": f"Default spoken voice set to `{chosen}` (Chirp 3 HD)." + (
                        f" It does not change the voice of those who have chosen their own: {', '.join(own)}. Ask them for it." if own else "")}
                st = self.tts.status()
                slot_lines = [f"  - {s['slot']}: {s['used_chars']:,}/{s['cap_chars']:,} chars used" for s in st["slots"]]
                return {
                    "ok": True,
                    "command": "/voice",
                    "reply": (
                        f"Voice (Chirp 3 HD): {'ready' if st['configured'] else 'no API key'} | "
                        f"mode: `{st['voice_mode']}` | default voice: `{st['voice_default']}` | "
                        f"rate: `{st['speaking_rate']:.2f}x`\n"
                        + ("\n".join(slot_lines) if slot_lines else "  (no keys configured)")
                        + "\nUsage: `/voice auto|always|off|rate <0.25..2.0>|status|<VoiceName>`"
                    ),
                }

            if cmd in ("/allow_computer", "/approve_computer", "/deny_computer", "/revoke_computer"):
                allow = cmd in ("/allow_computer", "/approve_computer")
                with self.store.tx():
                    check_command()
                    state = self.computer.status()
                    asked = state["pending"]
                    # He has named her, or writes this in the letters of a companion, and she is asking or nobody is. So he means her, and not the one
                    # who has asked first, or all of them.
                    named = bid if addressed or bid != "primary" and not claim_telegram_command and (self.computer.asks(bid) or not asked) else ""
                    if claim_telegram_command and cmd != "/revoke_computer" and not named:
                        # There he answers the request that was announced last. It may have been decided on the page since.
                        announced = str(self.store.kv_get("telegram_last_cu_req") or "").partition("|")[0]
                        if asked and not announced.endswith(asked["requested_at"]):
                            return {"ok": False, "command": cmd, "reply": "This request is no longer waiting. Look at what is asked now."}
                        if allow and announced and not asked and state["mode"] == "ask":
                            self.store.kv_set("telegram_last_cu_req", "")
                            return {"ok": False, "command": cmd, "asks_again": True,
                                    "reply": "Nobody is waiting for Computer Use any more. Send the command again to give it to all residents."}
                    try:
                        if allow:
                            grant = self.computer.grant_access(arg or 30, granted_by=channel, shown=asked, to=named)
                            reply = (f"Computer Use granted for {grant['minutes']} minutes to {self.names_of([grant['granted_to']])} "
                                     f"(until {grant['until'][:16]} UTC).")
                        elif cmd == "/deny_computer":
                            denied = self.computer.deny_access(shown=asked, to=named)
                            reply = (f"Computer Use denied to {self.names_of([denied['being_id']])}." if denied else
                                     f"{self.names_of([named])} is not asking for Computer Use." if named else "Nobody is asking for Computer Use.")
                        else:
                            reply = self.revoke_computer()
                    except ValueError as exc:
                        forget_failed_command()
                        return {"ok": False, "command": cmd, "reply": str(exc)}
                state = self.computer.status()
                if cmd == "/deny_computer" and state["active"] and state["mode"] == "ask":
                    going_on = [f"{self.names_of([who])} may go on until {until[:16]} UTC" for who, until in sorted(state["grants"].items())]
                    reply += f" {', '.join(going_on)}, /revoke_computer ends it."
                self.publish("computer_use_updated", state)
                return {"ok": True, "command": cmd, "reply": reply}

            if cmd in ("/approval", "/approve", "/reject"):
                arg = arg.removeprefix("#")  # as the home writes it
            if cmd in ("/approval", "/approve", "/reject") and arg and parse_row_id(arg) is None:
                return {"ok": False, "command": cmd, "reply": "Invalid approval ID."}
            if cmd == "/approval":
                item = self.approvals.get(int(arg)) if arg else None
                if not item:
                    return {"ok": False, "command": cmd, "reply": "Use /approval <existing ID>."}
                detail = self.approvals.format_payload_preview(item)
                return {"ok": True, "command": cmd, "reply": (
                    f"#{item['id']} [{item['status']}] {item['being_id']} ({item['action_type']}) {item['summary']}\n{detail}\n{item['result']}"
                ).strip()}

            if cmd == "/approve":
                if not arg.isdigit():
                    pend = self.approvals.list(status="pending", limit=-1)
                    if not pend:
                        return {"ok": True, "command": "/approve", "reply": "No pending approvals."}
                    lines = []
                    for p in pend:
                        preview = self.approvals.format_payload_preview(p, max_body=160)
                        extra = ("\n  " + preview.replace("\n", "\n  ")) if preview else ""
                        lines.append(f"- #{p['id']} [{p['action_type']}] {p['being_id']} — {p['summary']}{extra}")
                    return {"ok": True, "command": "/approve", "reply": _listed("Pending approvals (full details: /approval <id>):", lines, 10, "approvals list")
                            + "\nReply `/approve <id>` or `/reject <id>`."}
                res = self.approvals.decide(int(arg), approve=True, decided_by=channel, check_command=check_command)
                if claim_telegram_command and res.get("busy"):
                    raise ApprovalBusy()
                return {"ok": bool(res.get("ok")), "command": "/approve", "status": res.get("status"),
                        "reply": res.get("error") or f"Approval #{arg} → `{res['status']}`. {res.get('result', '')}".strip()}

            if cmd == "/reject":
                if not arg.isdigit():
                    return {"ok": False, "command": "/reject", "reply": "Usage: `/reject <approval_id>`"}
                res = self.approvals.decide(int(arg), approve=False, decided_by=channel, check_command=check_command)
                if claim_telegram_command and res.get("busy"):
                    raise ApprovalBusy()
                return {"ok": bool(res.get("ok")), "command": "/reject", "reply": res.get("error") or f"Approval #{arg} rejected."}

            if cmd == "/briefing":
                res = self.proactive.trigger_briefing(bid, wake_now=True, manual=True, check_command=check_command)
                if wake_async and not self.is_paused():
                    self.wake_being_async(bid, "pending", signal_id=res["signal"]["id"])
                return {"ok": True, "command": "/briefing", "reply": f"Morning briefing triggered for {being['name']} ({res['day']})."
                        + " The home is paused, so it comes after /resume." * self.is_paused()}

            if cmd == "/monitors":
                mons = self.monitors.list_monitors(bid)
                if not mons:
                    return {"ok": True, "command": "/monitors", "reply": f"{being['name']} has no background monitors."}
                lines = [" - ".join(filter(None, (f"- #{m['id']} [{m['kind']}] {m['name']} ({'on' if m['enabled'] else 'off'}, every {m['interval_minutes']}m)",
                                                  self.monitors.last_look(m)))) for m in mons]
                return {"ok": True, "command": "/monitors", "reply": "Monitors:\n" + "\n".join(lines)}

            if cmd == "/tasks":
                tasks = self.subagents.list_tasks(bid, limit=15)
                if not tasks:
                    return {"ok": True, "command": "/tasks", "reply": f"{being['name']} has no background tasks."}
                lines = [f"- #{t['id']} [{t['status']}] ({progress(t)}): {t['goal'][:80]}" for t in tasks]
                return {"ok": True, "command": "/tasks", "reply": "The newest background tasks:\n" + "\n".join(lines)}

            if cmd == "/skills":
                sks = SkillManager(self.config.rooms_dir, bid).list_skills()
                if not sks:
                    return {"ok": True, "command": "/skills", "reply": f"{being['name']} has saved no playbooks in room/skills/ yet."}
                lines = [f"- `{s['slug']}` — {s['name']}: {s['summary'][:90]}" for s in sks]
                return {"ok": True, "command": "/skills", "reply": _listed("Saved skills:", lines, 30, "skills")}

            if cmd == "/peers":
                peers = self.federation.list_peers()
                if not peers:
                    return {"ok": True, "command": "/peers", "reply": "No federation peers configured."}
                lines = [f"- {p['name']} ({p['url']}, {'on' if p['enabled'] else 'off'})" for p in peers]
                return {"ok": True, "command": "/peers", "reply": "Federation peers:\n" + "\n".join(lines)}

        # Quote context is only for normal letters, never command parsing.
        quote_prefix = "\n\n[Telegram reply context — quoted, not a new instruction]: "
        # A legacy quote only participates in exact receipt comparison. Never
        # put unverified cache entries or Telegram's raw quote in the new letter.
        old_rendering = cleaned + quote_prefix + legacy_reply_context if legacy_reply_context else None
        if reply_context:
            cleaned += quote_prefix + reply_context

        # Normal letter to being (transactional with optional Telegram update_id dedup & offset advance)
        now = utc_now()
        duplicate_id: int | None = None
        receipt: dict[str, Any] = {}
        with delivery_transaction(self.store, self.config.home, pending_downloads) as (c, stage):
            # A different process can change the active mailbox or pairing
            # while we wait for SQLite's writer. Never acknowledge a stale route.
            self.config.refresh()
            if delivery_current and not delivery_current():
                return {"ok": False, "skipped": "configuration_changed"}
            # A suspended browser can retry even after the daily receipt
            # sweep, or after a newer letter has arrived from another device.
            web_id = next((k.split(":", 1)[1] for k in seen_keys if k.startswith("web_sent:")), None) if channel == "web" else None
            if idempotency:
                from .tasks import IdempotencyLedger

                ledger = IdempotencyLedger(self.store, namespace="web-message")
                key, digest = idempotency
                entry = ledger.check_or_record(key, digest, lookup_only=True)
                if entry["status"] == "conflict":
                    return {"ok": False, "error": entry["error"], "http_status": 409}
                if entry["status"] == "replayed":
                    return {**entry["response"], "duplicate": True, "idempotency_replayed": True}
            if web_id is not None and c.execute("SELECT 1 FROM messages WHERE web_sent_id=?", (web_id,)).fetchone():
                return {"ok": True, "duplicate": True, "being_id": bid}
            receipts = {key: self.store.kv_get(key) for key in seen_keys}
            if prior := next(filter(None, receipts.values()), None):
                # An overlapping inbox reader may have classified the sender
                # before an address correction. Keep that receipt recoverable.
                for key, receipt in receipts.items():
                    if not receipt:
                        self.store.kv_set(key, prior)
                return {"ok": True, "duplicate": True, "being_id": bid}
            if telegram_update_id is not None:
                dup = c.execute(
                    "SELECT id, recipient_id, content FROM messages WHERE telegram_update_id = ? LIMIT 1",
                    (int(telegram_update_id),),
                ).fetchone()
                if dup is not None:
                    # A pre-upgrade receipt with no bot identity cannot
                    # acknowledge a different letter from the new bot.
                    legacy = int(dup["id"]) <= self.store.kv_get("telegram_unscoped_through", 0)
                    if legacy and (atts or dup["recipient_id"] != bid or dup["content"] not in (cleaned, old_rendering)):
                        c.execute("UPDATE messages SET telegram_update_id=NULL WHERE id=?", (dup["id"],))
                    else:
                        duplicate_id = int(dup["id"])
            if duplicate_id is None:
                cur = c.execute(
                    "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at, attachments, telegram_update_id, web_sent_id, habit_eligible) "
                    "VALUES ('creator', 'creator', 'being', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        bid,
                        cleaned,
                        channel,
                        now,
                        json.dumps(atts, ensure_ascii=False),
                        int(telegram_update_id) if telegram_update_id is not None else None,
                        web_id,
                        int(habit_eligible and self.config.life_partner_mode),
                    ),
                )
                msg_id = int(cur.lastrowid)
                direct = text if owner_text is None else owner_text
                if channel in ("web", "cli", "telegram", "telegram_voice", "email") and direct.strip():
                    from .tasks import TaskContinuityManager

                    tasks = TaskContinuityManager(self.store)
                    match_reply = True
                    if self.config.task_routing_enabled and channel in ("web", "cli", "telegram"):
                        last = c.execute(
                            "SELECT sender_type, content FROM messages WHERE id < ? AND "
                            "((recipient_id=? AND sender_type='creator') OR (sender_id=? AND recipient_type='creator')) "
                            "ORDER BY id DESC LIMIT 1", (msg_id, bid, bid),
                        ).fetchone()
                        previous = last["content"] if last and last["sender_type"] == "being" else ""
                        routed = tasks.process_owner_message(
                            bid, message_id=msg_id, text=direct, channel=channel,
                            previous_being_message=previous, running_episode=being["status"] == "awake",
                            cancel_job_fn=lambda jid: self.subagents.cancel_owner_job(jid, being_id=bid),
                        )
                        match_reply = routed["kind"] in {"chat", "reference", "reply", "acceptance", "social"} and "task" not in routed
                        if routed["kind"] == "reference":
                            tasks.resume_external(bid, task_id=routed["task"]["id"], sender="creator",
                                                  channel=channel, text=direct, cursor=f"message:{msg_id}")
                        if routed["ack"]:
                            receipt["task_receipt"] = {"kind": routed["kind"], "ack": routed["ack"]}
                    if match_reply:
                        tasks.resume_external(bid, sender="creator", channel=channel, text=direct, cursor=f"message:{msg_id}")
                if idempotency:
                    ledger.check_or_record(key, digest, response={"ok": True, "message_id": msg_id, "being_id": bid, **receipt})
                for key in seen_keys:
                    self.store.kv_set(key, True)
                c.execute("UPDATE beings SET wake_requested_at = ? WHERE id = ?", (now, bid))
            else:
                msg_id = duplicate_id

            if telegram_context and telegram_update_id is not None and duplicate_id is None:
                # Bind replies to the actual recipient in the letter transaction.
                # Commands never reach this point.
                key, quote = telegram_context
                quote = quote or f"[message #{msg_id}] {cleaned[:300]}"  # a photo, a file or a place without words. She must know which one he answers
                self.store.note_telegram_letters("inbound", {key: {"sender": bid, "text": quote}})
            if advance_telegram_offset is not None and int(advance_telegram_offset) > 0:
                next_off = int(advance_telegram_offset)
                off_row = c.execute("SELECT value FROM kv WHERE key = 'telegram_offset'").fetchone()
                cur_off = 0
                if off_row is not None:
                    try:
                        cur_off = int(json.loads(off_row["value"]) or 0)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        cur_off = 0
                if next_off > cur_off:
                    c.execute(
                        "INSERT INTO kv(key, value, updated_at) VALUES ('telegram_offset', ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (json.dumps(next_off), now),
                    )

            if pending_downloads and duplicate_id is None:
                self.store.kv_set("last_download_commit", stage.name)
                publish_downloads(pending_downloads, stage=stage)

        if duplicate_id is not None:
            return {"ok": True, "duplicate": True, "message_id": duplicate_id, "being_id": bid}

        self.publish("message_from_creator", {"id": msg_id, "being_id": bid, "content": cleaned, "channel": channel, "created_at": now})
        try:
            self.habits.compute_telemetry(bid)
        except Exception:
            pass

        if skip_wake:
            return {**receipt, "ok": True, "message_id": msg_id, "being_id": bid, "waking": False}

        if wake_async and not self.is_paused():
            self.wake_being_async(bid, "pending")
            return {**receipt, "ok": True, "message_id": msg_id, "being_id": bid, "waking": True}

        if not wake_async and not self.is_paused():
            ep = self.wake_being(bid, "pending")
            return {**receipt, "ok": True, "message_id": msg_id, "being_id": bid, "episode": ep}

        return {**receipt, "ok": True, "message_id": msg_id, "being_id": bid, "waking": False, "paused": True}

    # ---- Waking, Dreaming, LoRA Export ----

    def reserve_task_slot(self, limit: int, *, kind: str = "worker") -> _HomeLock | None:
        # Keep these stable files even after release. Unlinking could allow
        # two processes to lock different inodes for the same slot.
        # Serialize admission, including slots above a newly lowered limit.
        # Old slot files remain on disk even when no task owns them.
        with self.store.tx():
            occupied = 0
            for path in self.config.home.glob(f".{kind}-slot-*.lock"):
                probe = _HomeLock(path)
                if probe.acquire():
                    probe.release()
                else:
                    occupied += 1
                    if occupied >= limit:
                        return None
            for index in range(limit):
                slot = _HomeLock(self.config.home / f".{kind}-slot-{index}.lock")
                if slot.acquire():
                    return slot
        return None

    def approval_lock(self, approval_id: int) -> _HomeLock:
        return _HomeLock(self.config.home / f".approval-{int(approval_id)}.lock")

    def task_lock(self, task_id: int) -> _HomeLock:
        return _HomeLock(self.config.home / f".task-{task_id}.lock")

    @property
    def daemon_running(self) -> bool:
        return self._daemon_started

    def _lock_for(self, being_id: str) -> _HomeLock:
        with self._lock_guard:
            if being_id not in self._wake_locks:
                key = hashlib.sha256(being_id.encode()).hexdigest()[:24]
                self._wake_locks[being_id] = _HomeLock(self.config.home / f".wake-{key}.lock")
            return self._wake_locks[being_id]

    def work_in_progress(self) -> list[str]:
        """Snapshot live work without recovering or cancelling other processes."""
        def owned(lock: _HomeLock) -> bool:
            if not lock.acquire(shared=True):
                return True
            lock.release()
            return False

        active = []
        with self.store.tx() as c:
            for row in c.execute("SELECT id, name, status FROM beings ORDER BY id"):
                if row["status"] != "sleeping":
                    active.append(f"{row['name']} ({row['status']})")
                elif owned(self._lock_for(row["id"])):
                    active.append(f"{row['name']} (wake in progress)")
                for mail in self.approvals.recent_deliveries(row["id"], limit=0):
                    if mail["status"] == "sending":
                        active.append(f"email #{mail['id']} (sending)")
            for row in c.execute(f"SELECT id FROM pending_approvals WHERE status='approved' AND action_type IN {HOME_ACTIONS}"):
                if owned(self.approval_lock(row["id"])):
                    active.append(f"approval #{row['id']} (connecting)")
            # The daemon recovers orphaned records. Only a live worker
            # owns the task lock from queue admission to completion.
            workers = 0
            for row in c.execute("SELECT id, status FROM background_tasks WHERE status IN ('queued','running')"):
                if owned(self.task_lock(row["id"])):
                    active.append(f"task #{row['id']} ({row['status']})")
                    workers += 1
            # A cancelled task keeps its slot until the provider returns.
            slots = sum(owned(_HomeLock(p)) for kind in ("worker", "cli") for p in self.config.home.glob(f".{kind}-slot-*.lock"))
            if slots > workers:
                active.append(f"background workers starting or stopping ({slots - workers})")
            if owned(_HomeLock(self.config.home / ".lora.lock")):
                active.append("LoRA training")
        return active

    def _recover_abandoned_wake(self, being_id: str) -> None:
        """Only the current wake lock holder may recover a crashed CLI or daemon."""
        with self.store.tx() as c:
            c.execute(
                "UPDATE beings SET status='sleeping', wake_requested_at=CASE "
                "WHEN status='awake' THEN COALESCE(wake_requested_at, ?) ELSE wake_requested_at END "
                "WHERE id=? AND status IN ('awake','dreaming')", (utc_now(), being_id),
            )

    def _pending_trigger(self, being_id: str) -> str | None:
        """Recheck the queue under the wake lock. Another worker may have finished it."""
        with self.store.tx():
            if self.is_paused():
                return None
            row = self.store.query_one(
                "SELECT wake_requested_at FROM beings WHERE id=? AND status='sleeping' "
                "AND (wake_requested_at IS NOT NULL OR next_wake_at <= ?)",
                (being_id, utc_now()),
            )
            if not row:
                return None
            # A provider retry becomes due through next_wake_at. Inspect its
            # original inputs before treating it as an ordinary scheduled wake.
            senders = {
                r["sender_type"] for r in self.store.query(
                    "SELECT DISTINCT sender_type FROM messages WHERE recipient_type='being' "
                    "AND recipient_id=? AND read_at IS NULL AND requests_wake=1", (being_id,),
                )
            }
            if "creator" in senders:
                return "creator"
            signal = self.store.query_one(
                "SELECT category, severity FROM life_signals WHERE being_id=? AND consumed_at IS NULL "
                "ORDER BY CASE WHEN severity!='urgent' THEN 3 WHEN category='briefing' THEN 0 "
                "WHEN category='life_checkin' THEN 1 ELSE 2 END, id DESC LIMIT 1", (being_id,),
            )
            if not signal or signal["severity"] != "urgent":
                for sender in ("peer", "being"):
                    if sender in senders:
                        return sender
            if signal and (signal["severity"] == "urgent" or row["wake_requested_at"]):
                category = signal["category"]
                return category if category in ("briefing", "life_checkin") else "urgent_signal"
            # A recovered episode will restore its own trigger.
            return "schedule"

    def expect_letters(self, seconds: float) -> None:
        """More letters of the creator may be on their way, like the other photos of an album. She wakes when they have come."""
        self._more_letters_until = time.monotonic() + seconds

    def wake_being_async(self, being_id: str, trigger: str = "schedule", *, signal_id: int | None = None) -> None:
        threading.Thread(target=self.wake_being, args=(being_id, trigger),
                         kwargs={"signal_id": signal_id}, daemon=True).start()

    def wake_being(
        self, being_id: str, trigger: str = "schedule", *, signal_id: int | None = None,
    ) -> dict[str, Any]:
        self.config.refresh()
        lock = self._lock_for(being_id)
        if not lock.acquire():
            return {"ok": True, "skipped": "already_awake", "being_id": being_id}
        self._unsettled.pop(being_id, None)
        self._resting.pop(being_id, None)
        try:
            with self.store.tx() as c:  # an alert that came up in a waking which was cut off before her reply: she has not read it
                c.execute("UPDATE life_signals SET episode_id=NULL WHERE consumed_at IS NULL AND episode_id IN "
                          "(SELECT id FROM episodes WHERE being_id=? AND status='running' AND steps > 0)", (being_id,))
            queued = trigger == "pending"
            # A short-lived command can finish before its CLI keeper.
            # Both "say" (pending) and "wake" (manual) can run without a heartbeat.
            if not self._daemon_started:
                self.cli_agents.sweep()
                self.subagents.deliver_pending_notices()
            if queued:
                latest = time.monotonic() + 30
                while time.monotonic() < min(latest, self._more_letters_until):
                    if self._stop_event.wait(0.1):
                        return {"ok": True, "skipped": "stopping", "being_id": being_id}
                self._recover_abandoned_wake(being_id)
            refresh_calendar = not queued or not self.is_paused()
            self.monitors.dismiss_disabled_prompts(locked_being=being_id, before_calendar_refresh=refresh_calendar)
            if refresh_calendar:
                self.monitors.refresh_calendar_before_wake(being_id)
            # Rebuild a stale prompt once, outside the write transaction and
            # before calling a model. Further changes wait for the next tick.
            for _ in range(2):
                self._follow_his_choice()
                self._dismiss_model_notices(self.router.away(), locked_being=being_id)
                if queued:
                    if signal_id is not None:
                        signal = self.store.query_one(
                            "SELECT s.consumed_at, e.status FROM life_signals s LEFT JOIN episodes e ON e.id=s.episode_id "
                            "WHERE s.id=? AND s.being_id=?", (signal_id, being_id),
                        )
                        if not signal or signal["consumed_at"]:
                            if signal and signal["status"] == "done":
                                return {"ok": True, "skipped": "already_handled", "being_id": being_id}
                            status = (signal or {}).get("status") or "withdrawn"
                            return {"ok": False, "error": f"Briefing episode {status}", "being_id": being_id}
                    pending = self._pending_trigger(being_id)
                    if pending is None:
                        return {"ok": True, "skipped": "not_due", "being_id": being_id}
                    # Queue selection already retired disabled automatic prompts.
                    # A manual briefing can be due solely through retry backoff.
                    trigger = pending
                elif trigger in ("briefing", "life_checkin") and not self.config.life_partner_mode:
                    being_now = self.get_being(being_id)
                    if not being_now or not being_now.get("wake_requested_at"):
                        return {"ok": True, "skipped": "automatic_prompt_disabled", "being_id": being_id}
                ways = self._ways(being_id)
                res = run_episode(
                    store=self.store,
                    memory=self.memory,
                    router=self.router,
                    config=self.config,
                    being_id=being_id,
                    trigger=trigger,
                    pending_trigger=self._pending_trigger if queued else None,
                    signal_id=signal_id,
                    animals=self.animals,
                    feeds=self.feeds,
                    computer=self.computer,
                    browser=self.browser,
                    connectors=self.connectors,
                    mcp=self.mcp,
                    monitors=self.monitors,
                    approvals=self.approvals,
                    subagents=self.subagents,
                    federation=self.federation,
                    habits=self.habits,
                    on_event=self.publish,
                    more_letters_expected=lambda: time.monotonic() < self._more_letters_until,
                )
                if not queued or res.get("skipped") not in ("trigger_changed", "prompt_changed") or time.monotonic() < self._more_letters_until:
                    break  # if an album has just begun to come in, the next heartbeat waits for the rest of it
            if res.get("skipped"):
                return res
            with self.store.tx() as c:  # see _try_again_after_a_change()
                if res.get("ok"):
                    c.execute("DELETE FROM kv WHERE key = ?", (f"failed_with:{being_id}",))
                else:
                    self.store.kv_set(f"failed_with:{being_id}", {
                        "ways": ways, "until": c.execute("SELECT next_wake_at FROM beings WHERE id = ?", (being_id,)).fetchone()["next_wake_at"]})
            # Trigger automatic dreaming if enough unconsolidated episodes accumulated
            if res.get("ok") and not res.get("skipped") and should_dream(
                    self.store, being_id, threshold=self.config.dream_every_episodes,
                    respect_cooldown=self.config.dream_hygiene_enabled):
                try:
                    self.dream_being(being_id, acquire_lock=False)
                except Exception as exc:
                    log.warning("Dream consolidation skipped: %s", exc)
            return res
        except Exception as exc:
            # run_episode ends a failed waking itself, unless it broke down before the start, could not save that, or
            # the conversation is to be resumed.
            log.exception("Waking %s failed", being_id)
            self._rest(being_id, retry_when_free=isinstance(exc, sqlite3.OperationalError))
            return {"ok": False, "being_id": being_id, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if being_id not in self._unsettled and (self.router.lost or self.router._recovered_specs):
                with contextlib.suppress(Exception):
                    self._tell_of_lost_models(locked_being=being_id)
            lock.release()

    def _rest(self, being_id: str, *, retry_when_free: bool = False) -> None:
        """Put a being who broke down in a waking to sleep for 10 minutes, as soon as the database allows."""
        in_ten_minutes = datetime.fromtimestamp(time.time() + 600, timezone.utc).isoformat(timespec="seconds")
        if not retry_when_free:
            self._resting[being_id] = (time.monotonic() + 600, in_ten_minutes)
        self._unsettled[being_id] = (utc_now(), in_ten_minutes)
        self._settle(owned=being_id)

    def _settle(self, *, owned: str | None = None) -> bool:
        """Carry out what `_rest` asked for. False if the database refuses, which leaves it to the next heartbeat."""
        for being_id, (since, until) in list(self._unsettled.items()):
            if owned is not None and owned != being_id:
                continue
            # A different process can acquire the same wake within the same
            # timestamp second. Never settle over a live worker.
            lock = self._lock_for(being_id) if owned is None else None
            if lock and not lock.acquire():
                continue
            try:
                if self._unsettled.get(being_id) != (since, until):
                    continue
                deadline, delay = until, 600.0
                with self.store.tx() as c:
                    # An interrupted tool turn keeps the first prompt. The
                    # recovery timer still yields to her own earlier alarm.
                    row = c.execute("SELECT state FROM beings WHERE id=?", (being_id,)).fetchone()
                    if row:
                        with contextlib.suppress(ValueError, TypeError, AttributeError, OverflowError):
                            alarm = alarm_ahead(json.loads(row["state"]), since=since)
                            if alarm and alarm < until:
                                delay = max(0.0, datetime.fromisoformat(alarm).timestamp() - time.time())
                                deadline = alarm
                    settled = c.execute(  # unless another process has woken her again since
                        "UPDATE beings SET status = 'sleeping', next_wake_at = ? "
                        "WHERE id = ? AND status != 'sleeping' AND COALESCE(last_wake_at, '') <= ?",
                        (deadline, being_id, since),
                    ).rowcount
                if settled or (deadline != until and being_id in self._resting):
                    self._resting[being_id] = (time.monotonic() + delay, deadline)
            except sqlite3.Error as exc:
                log.warning("Could not put %s to sleep yet: %s", being_id, exc)
                if owned is None and "locked" not in str(exc):
                    self._daily_copy()  # on a full disk the oldest copies make way for that of today, and then there is room for the rest
                return False
            except (ValueError, OverflowError):  # an id that SQLite cannot store, so there is no such being
                pass
            finally:
                if lock:
                    lock.release()
            if self._unsettled.get(being_id) == (since, until):
                self._unsettled.pop(being_id, None)
        return True

    def dream_being(
        self, being_id: str, *, acquire_lock: bool = True, check_command: Callable[[], None] | None = None,
        commit_command: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        lock = self._lock_for(being_id)
        if acquire_lock and not lock.acquire():
            return {"consolidated": 0, "insights": [], "focus_threads": [], "skipped": "busy"}
        try:
            row = self.store.query_one("SELECT * FROM beings WHERE id = ?", (being_id,))
            if not row:
                raise ValueError(f"Being not found: {being_id}")
            with self.store.tx() as c:
                if check_command:
                    check_command()
                if acquire_lock:
                    # An interrupted worker can leave the only pending
                    # letter reserved in an awake episode. Keep its retry.
                    self._recover_abandoned_wake(being_id)
                c.execute("UPDATE beings SET status = 'dreaming' WHERE id = ?", (being_id,))
            self.publish("dream_started", {"being_id": being_id})
            try:
                res = consolidate_sleep(self.store, self.memory, self.router, row, life_partner_mode=self.config.life_partner_mode,
                                        on_consolidated=commit_command)
            finally:
                with self.store.tx() as c:
                    c.execute("UPDATE beings SET status = 'sleeping' WHERE id = ?", (being_id,))
            self.publish("dream_done", {"being_id": being_id, **res})
            return res
        finally:
            if acquire_lock:
                lock.release()

    def export_lora(self, being_id: str = "primary") -> dict[str, Any]:
        being = self.get_being(being_id)
        if not being:
            raise ValueError(f"Being not found: {being_id}")
        res = export_lora_dataset(self.store, being["id"], self.config.exports_dir)
        self.store.log_event("lora_exported", res, being_id=being["id"])
        return res

    def train_lora(
        self, being_id: str = "primary", *, base_model: str = "", iters: int = 120, auto_month: str = "",
    ) -> dict[str, Any]:
        being = self.get_being(being_id)
        if not being:
            raise ValueError(f"Being not found: {being_id}")
        lock = _HomeLock(self.config.home / ".lora.lock")
        acquired = False
        try:
            # Serialize admission with pause and wait-sleep. Release SQLite
            # before starting the trainer, which can run for an hour.
            with self.store.tx():
                if auto_month:
                    self.config.refresh()
                    if (self.is_paused() or not self.config.lora_auto_monthly or not self.config.lora_base_model
                            or self.store.kv_get("last_auto_lora_month") == auto_month):
                        return {"ok": True, "skipped": "not_due"}
                acquired = lock.acquire()
                if not acquired:
                    if auto_month:
                        return {"ok": True, "skipped": "training_busy"}
                    return {"ok": False, "error": "A training is running already."}
            try:
                result = run_lora_training(
                    self.store,
                    being_id=being["id"],
                    exports_dir=self.config.exports_dir,
                    adapters_dir=self.config.home / "adapters",
                    base_model=base_model or self.config.lora_base_model,
                    iters=iters,
                    training_lock_fd=lock.fileno() if os.name == "posix" else None,
                    auto_month=auto_month,
                )
            except sqlite3.Error:
                raise  # the result could not be committed
            except Exception:
                if auto_month:
                    self.store.kv_set("last_auto_lora_month", auto_month)
                raise
            # A completed check (including too few samples) counts once.
            # An interrupted process leaves training due after restart.
            if auto_month and self.store.kv_get("last_auto_lora_month") != auto_month:
                self.store.kv_set("last_auto_lora_month", auto_month)
            return result
        finally:
            if acquired:
                lock.release()

    # ---- Queries for UI / CLI ----

    def conversation(self, being_id: str, limit: int = 80, *, before: int = 2**63 - 1) -> list[dict[str, Any]]:
        """The newest letters between a resident and the creator, or the newest of those that came before one of them."""
        rows = self.store.query(
            "SELECT * FROM messages WHERE id < ? AND "
            "((sender_type = 'creator' AND recipient_id = ?) OR (sender_id = ? AND recipient_type = 'creator')) "
            "ORDER BY id DESC LIMIT ?",
            (before, being_id, being_id, limit),
        )
        rows.reverse()
        for r in rows:
            raw_att = r.get("attachments")
            parsed: list[dict[str, Any]] = []
            if isinstance(raw_att, str) and raw_att.strip():
                try:
                    val = json.loads(raw_att)
                    if isinstance(val, list):
                        parsed = val
                except Exception:
                    parsed = []
            elif isinstance(raw_att, list):
                parsed = raw_att
            for item in parsed:
                if isinstance(item, dict) and item.get("path"):
                    if item.get("kind") == "image" or not item.get("filename"):
                        # Media is served by its stored basename. Old email
                        # rows contain the original MIME label instead.
                        item["filename"] = Path(str(item["path"])).name
            r["attachments"] = parsed
        return rows

    @staticmethod
    def _beginning(note: str) -> str:
        """The first 1000 characters or so. Half a link would lead somewhere else, so the last word is left out if it is cut."""
        cut = re.search(r"\s\S{0,300}$|https?://\S*$", note[:1000])
        return f"{note[:cut.start() if cut else 1000]} …"

    def whole_note(self, being_id: str, note_id: int) -> dict[str, Any]:
        """All of a note, and its newest earlier versions. Those of all notes together would be megabytes at every refresh of the page."""
        note = self.store.query_one("SELECT content FROM notes WHERE being_id = ? AND id = ?", (being_id, note_id)) or {"content": ""}
        return {"content": note["content"], "versions": self.store.query(
            "SELECT content, saved_at FROM note_versions WHERE being_id = ? AND note_id = ? ORDER BY id DESC LIMIT 10", (being_id, note_id))}

    def waking_steps(self, being_id: str, episode_id: int) -> list[dict[str, Any]]:
        """What the journal shows of a waking when somebody opens it."""
        shown = lambda said, most=20_000: said if len(said) <= most else f"{said[:most]} … ({most:,} / {len(said):,})"  # noqa: E731
        row = self.store.query_one("SELECT messages FROM episodes WHERE being_id = ? AND id = ?", (being_id, episode_id)) or {}
        try:
            return [
                {"role": "tool", "tool_name": turn.get("tool_name"), "content": shown(str(turn.get("content")))} if turn.get("role") == "tool"
                else {"role": "assistant", "thinking": turn.get("thinking"), "text": turn.get("text"),
                      "tool_calls": [{"name": call.get("name"), "arguments": call.get("arguments")} for call in turn.get("tool_calls") or []]}
                for turn in json.loads(row.get("messages") or "[]") if turn.get("role") in ("assistant", "tool")
            ]
        except Exception:  # damaged
            return []

    def display_status(self, being: dict[str, Any]) -> str:
        from .scheduled_events import ScheduledEventManager

        if being["status"] == "sleeping":
            return ScheduledEventManager(self.store).display_status(being["id"])
        return being["status"]

    def being_overview(self, being_id: str) -> dict[str, Any]:
        being = self.get_being(being_id)
        if not being:
            raise ValueError(f"Being not found: {being_id}")
        being["display_status"] = self.display_status(being)
        bid = being["id"]
        notes = self.store.query(
            "SELECT id, title, content, created_at, updated_at, episode_id, "
            "(SELECT MIN(COUNT(*), 10) FROM note_versions WHERE note_id = notes.id) AS versions FROM notes WHERE being_id = ? ORDER BY updated_at DESC",
            (bid,),
        )
        for note in notes:  # see whole_note()
            note["whole"] = len(note["content"]) if len(note["content"]) > 1000 else None
            note["content"] = self._beginning(note["content"]) if note["whole"] else note["content"]
        positions = self.store.query(
            f"SELECT *, {POSITION_HISTORY} FROM positions WHERE being_id = ? ORDER BY updated_at DESC",
            (bid,),
        )
        mental_models = self.store.query(
            "SELECT * FROM mental_models WHERE being_id = ? ORDER BY updated_at DESC LIMIT 20",
            (bid,),
        )
        memories = self.memory.recent_memories(bid, limit=40, include_superseded=True)
        episodes = self.store.query(  # their steps would be megabytes at every refresh of the page, see waking_steps()
            "SELECT id, trigger, status, started_at, ended_at, model, steps, summary, mood, intention, consolidated "
            "FROM episodes WHERE being_id = ? ORDER BY id DESC LIMIT 20",
            (bid,),
        )
        files = BeingRoom(self.config.rooms_dir, bid).list_files()  # tens of thousands after a `git clone`
        rels = self.store.query(
            "SELECT r.*, bf.name AS from_name, bt.name AS to_name FROM relationships r "
            "JOIN beings bf ON bf.id = r.from_being_id JOIN beings bt ON bt.id = r.to_being_id "
            "WHERE r.from_being_id = ? OR r.to_being_id = ? ORDER BY r.updated_at DESC",
            (bid, bid),
        )
        away = self.router.away(being["model"]).get(being["model"]) or {}
        return {
            "being": being,
            "messages": self.conversation(bid),
            "first_letter": self.store.query_one(
                "SELECT MIN(id) AS id FROM messages WHERE (sender_type = 'creator' AND recipient_id = ?) OR (sender_id = ? AND recipient_type = 'creator')",
                (bid, bid),
            )["id"],
            "notes": notes,
            "positions": positions,
            "mental_models": mental_models,
            "memories": memories,
            "episodes": episodes,
            "room_files": sorted(sorted(files, key=lambda file: file["modified"])[-500:], key=lambda file: file["path"]),
            "older_files": max(0, len(files) - 500),
            "older": {name: max(0, self.store.query_one(f"SELECT COUNT(*) AS n FROM {name} WHERE being_id = ?{only}", (bid,))["n"] - len(shown)) for name, shown, only in (
                ("memories", memories, " AND archived = 0"), ("mental_models", mental_models, ""), ("episodes", episodes, ""))},
            "relationships": rels,
            "animals": self.animals.list_animals(),
            "feeds": self.feeds.list_feeds(bid),
            "computer_use": self.computer.status(),
            "skills": SkillManager(self.config.rooms_dir, bid).list_skills(),
            "habits": self.habits.get_snapshot(bid),
            "model_away": away.get("said", ""),
            "model_away_since": away.get("since", ""),
        }

    def activity_snapshot(self, being_id: str = "primary") -> dict[str, Any]:
        """Live Activity View payload for Web UI & CLI."""
        self.config.refresh()
        connectors = self.connectors.status()
        being = self.get_being(being_id)
        bid = str(being["id"]) if being else ""
        beings = self.list_beings()
        recent_eps = (
            self.store.query(
                "SELECT id, being_id, trigger, status, started_at, ended_at, model, steps, summary, mood, intention "
                "FROM episodes WHERE being_id = ? ORDER BY id DESC LIMIT 12",
                (bid,),
            )
            if bid
            else []
        )
        skills_list = SkillManager(self.config.rooms_dir, bid).list_skills() if bid else []
        habits_snap = self.habits.get_snapshot(bid) if bid else {"telemetry": {}, "profile": {}, "updated_at": ""}
        return {
            "paused": self.is_paused(),
            "being_id": bid,
            "being": being,
            "beings": [
                {
                    "id": b["id"],
                    "name": b["name"],
                    "status": b["status"],
                    "display_status": self.display_status(b),
                    "model": b["model"],
                    "next_wake_at": b.get("next_wake_at"),
                    "last_wake_at": b.get("last_wake_at"),
                    "focus_threads": (b.get("state") or {}).get("focus_threads") or [],
                    "mood": (b.get("state") or {}).get("mood") or "",
                }
                for b in beings
            ],
            "focus_threads": ((being or {}).get("state") or {}).get("focus_threads") or [],
            "recent_episodes": recent_eps,
            "background_tasks": self.subagents.list_tasks(bid, limit=15) if bid else [],
            "pending_approvals": self.approvals.list(being_id=bid, status="pending", limit=-1) if bid else [],
            "recent_approvals": self.approvals.list(being_id=bid, limit=15) if bid else [],
            "recent_deliveries": self.approvals.recent_deliveries(bid) if bid else [],
            "email_triage": {
                "enabled": self.config.email_triage_enabled,
                "configured": connectors["email_configured"],
                "owner": self.monitors.triage_owner(),
            },
            "monitors": self.monitors.list_monitors(bid) if bid else [],
            "life_signals": self.monitors.recent_signals(bid, limit=20) if bid else [],
            "skills": skills_list,
            "peers": self.federation.list_peers(),
            "mcp_servers": self.mcp.list_servers(being_id=bid or None),
            "habits": habits_snap,
            "connectors": connectors,
            "proactive_config": {
                "task_routing_enabled": self.config.task_routing_enabled,
                "dream_hygiene_enabled": self.config.dream_hygiene_enabled,
                "life_partner_mode": bool(self.config.life_partner_mode),
                "user_timezone": str(self.config.user_timezone or ""),
                "morning_briefing_enabled": bool(self.config.morning_briefing_enabled),
                "morning_briefing_time": self.config.morning_briefing_time,
                "life_checkin_enabled": bool(self.config.life_checkin_enabled),
                "quiet_hours": [int(self.config.quiet_hours_start), int(self.config.quiet_hours_end)],
                "email_channel_enabled": bool(self.config.email_channel_enabled),
                "federation_enabled": bool(self.config.federation_enabled),
                "federation_listen": f"{self.config.federation_listen_host}:{self.config.federation_listen_port}",
            },
        }

    # ---- Background heartbeat loop ----

    def step_once(self, *, wake: bool = True) -> list[dict[str, Any]]:
        """Run sleep-active monitors/email/proactive checks and wake any due beings, unless `wake` leaves that to `pulse`."""
        recover_model_default(self.store, self.config)
        self.config.refresh()
        with although_the_disk_is_full():
            self.monitors.dismiss_disabled_prompts()
        if self._daemon_started and self.store.query_one(
            "SELECT id FROM background_tasks WHERE status IN ('queued', 'running') LIMIT 1"
        ):
            with although_the_disk_is_full():
                self.subagents.recover_orphaned_tasks()
        if self._daemon_started:
            with although_the_disk_is_full():
                self.cli_agents.sweep()
        if self.is_paused():
            self._daily_copy()  # letters still come in
            return []

        # Another process can exit after committing a report but before notifying us.
        self.subagents.deliver_pending_notices()
        self.approvals.deliver_pending_notices()

        # 1. Sleep-active deterministic monitors & email channel (0 LLM calls unless urgent!)
        try:
            self.monitors.tick_due()
        except Exception as exc:
            log.warning("Monitor tick failed: %s", exc)
        if self.is_paused():
            return []
        try:
            if self.email_channel.enabled:
                self.email_channel.tick_due(being_id="primary")
        except Exception as exc:
            log.warning("Email channel poll failed: %s", exc)
        if self.is_paused():
            return []
        try:
            self.proactive.tick_due()
        except Exception as exc:
            log.warning("Proactive engine tick failed: %s", exc)

        results: list[dict[str, Any]] = []
        if wake and not self._wake_due(results) or self.is_paused():
            return results

        # Tick adopted animals (Jev System One API or local fallback rules)
        try:
            animal_ticks = self.animals.tick_due()
            if animal_ticks:
                self.publish("animal_updated", {"ticks": animal_ticks})
        except Exception as exc:
            log.warning("Animal tick failed: %s", exc)

        try:
            self.memory.catch_up()
        except Exception as exc:
            log.warning("Indexing older letters and memories failed: %s", exc)

        # Daily web output TTL prune (runs BEFORE automatic backup; independent of web_enabled)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.store.kv_get("last_web_output_prune_day") != today:
            try:
                from ..tools.output_buffer import OutputBuffer
                ttl = int(getattr(self.config, "tool_output_ttl_days", 14))
                OutputBuffer(self.store).prune_web_outputs(ttl_days=ttl)
                self.store.kv_set("last_web_output_prune_day", today)
            except Exception as exc:
                log.warning("Daily web output prune failed: %s", exc)

        # Daily life_signals + stale kv housekeeping
        if self.store.kv_get("last_proactive_prune_day") != today:
            try:
                self.monitors.prune_old_signals(ttl_days=30)
                with self.store.tx() as c:
                    c.execute(
                        "DELETE FROM kv WHERE key LIKE 'tg_approval_notified:%' "
                        "AND CAST(SUBSTR(key, 22) AS INTEGER) IN ("
                        "  SELECT id FROM pending_approvals WHERE status != 'pending'"
                        ")"
                    )
                    c.execute("DELETE FROM kv WHERE key LIKE 'web_sent:%' AND value='true' AND updated_at < ?",
                              ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds"),))
                self.store.kv_set("last_proactive_prune_day", today)
            except Exception as exc:
                log.warning("Daily proactive housekeeping failed: %s", exc)

        self._daily_copy()
        self._tell_of_lost_models()

        # Daily automatic TTS cache retention sweep (preserves pending messages & active syntheses)
        tts_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.store.kv_get("last_tts_prune_day") != tts_today:
            try:
                pending_rows = self.store.query(
                    "SELECT id FROM messages WHERE sender_type = 'being' AND recipient_type = 'creator' AND delivered_telegram = 0"
                )
                pending_ids = [int(r["id"]) for r in pending_rows]
                failed_rows = self.store.query(
                    "SELECT key FROM kv WHERE key LIKE 'telegram_voice_failed:%' OR key LIKE 'tg_deliver_fail:%'"
                )
                failed_ids: list[int] = []
                for r in failed_rows:
                    tail = str(r["key"]).rsplit(":", 1)[-1]
                    if tail.isdigit():
                        failed_ids.append(int(tail))
                self.tts.prune_cache(pending_msg_ids=pending_ids, failed_msg_ids=failed_ids)
                self.store.kv_set("last_tts_prune_day", tts_today)
            except Exception as exc:
                log.warning("Daily TTS cache prune failed: %s", exc)

        # Optional monthly automated LoRA growth cycle (runs quietly once per month when configured)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        if self.config.lora_auto_monthly and self.config.lora_base_model and self.store.kv_get("last_auto_lora_month") != month:
            def train() -> None:
                try:
                    if not (res := self.train_lora("primary", auto_month=month))["ok"]:
                        log.warning("Monthly LoRA training failed: %s", res["error"])
                except Exception as exc:
                    log.warning("Monthly auto LoRA training skipped: %s", exc)
            if wake:
                train()
            else:
                threading.Thread(target=train, name="anima-lora", daemon=True).start()
        return results

    def _dismiss_model_notices(self, away: dict, *, locked_being: str | None = None) -> None:
        """Only the wake lock holder can rebuild a reserved first prompt."""
        # Two residents may be waiting if the first one's backup went
        # away. Once either delivered the notice, the other copy expires.
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
        rows = self.store.query(
            "SELECT s.id, s.being_id, s.episode_id, s.dedup_key, b.model, "
            "EXISTS (SELECT 1 FROM life_signals t WHERE t.dedup_key=s.dedup_key AND t.consumed_at BETWEEN ? AND ?) AS delivered "
            "FROM life_signals s JOIN beings b ON b.id=s.being_id "
            "WHERE s.dedup_key LIKE 'model_away:%' AND s.consumed_at IS NULL AND (s.episode_id IS NULL OR s.being_id=?)",
            (week_ago, utc_now(), locked_being),
        )
        stale = [row for row in rows
                 if row["delivered"] or row["model"] not in away or row["dedup_key"] != f"model_away:{row['model']}"]
        if stale:
            self.monitors._dismiss_pending(stale, locked_being=locked_being)

    def _persist_lost_models(self) -> dict[str, dict[str, str]] | None:
        """Merge and persist router outage state so short-lived CLI runs remember failing primary models."""
        self._follow_his_choice()
        try:
            # Only local changes since our last sync may override the database.
            # An idle daemon must not re-publish a failure the CLI already cleared.
            # Discovery takes the config lock before the router lock too.
            with self.store.tx(), self.config.locked(), self.router._state_lock:
                away = self.router.away()
                if self.store.kv_get("model_chosen") != self._model_chosen:
                    return away
                stored = self.store.kv_get("lost_models") or {}
                recovered = self.store.kv_get("model_recoveries") or {}
                merged = {}
                transitions = {}
                for spec, prev in stored.items():
                    if not isinstance(prev, dict) or prev.get("way") != self.router._mark_of(spec):
                        continue
                    answered = self.router._recovered_specs.get(spec)
                    if answered and answered >= str(prev.get("last") or ""):
                        # Keep a timestamp only on an actual transition. An older
                        # pending failure may still arrive from another worker.
                        transitions[spec] = answered
                    else:
                        merged[spec] = prev
                recovered.update(transitions)
                for spec, local in away.items():
                    if local == self._synced_losses.get(spec):
                        continue
                    recovered_at = recovered.get(spec, "")
                    if local["last"] <= recovered_at:
                        continue
                    if local["since"] <= recovered_at:
                        local["since"] = local["last"]
                    prev = merged.get(spec)
                    if prev:
                        latest = max((local, prev), key=lambda row: row.get("last") or "")
                        local = {**latest, "since": min(prev.get("since") or local["since"], local["since"])}
                    merged[spec] = local
                if merged != stored:
                    self.store.kv_set("lost_models", merged)
                if transitions:
                    self.store.kv_set("model_recoveries", recovered)
                self._synced_losses = merged
                self.router.lost = {spec: dict(record) for spec, record in merged.items()}
                self.router._recovered_specs.clear()
                return merged
        except sqlite3.Error:
            return None

    def _tell_of_lost_models(self, *, locked_being: str | None = None) -> None:
        """With a backup everything goes on. That a key was revoked he noticed weeks later, by the bill or because she had become dull."""
        away = self._persist_lost_models()
        if away is None:
            return
        beings = self.store.query("SELECT id, model, fallback_model, background_model FROM beings ORDER BY id != 'primary', created_at")
        with contextlib.suppress(sqlite3.Error):  # on a full disk nothing can be noted, and what makes room there comes after this
            self._dismiss_model_notices(away, locked_being=locked_being)
            week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
            eligible_by_spec: dict[str, list[str]] = {}
            for b in beings:
                if {b["fallback_model"], b["background_model"]} - {"", *away}:
                    eligible_by_spec.setdefault(b["model"], []).append(b["id"])
            with self.store.tx() as c:
                for spec, one in self.router.away(days=1).items():
                    dkey = f"model_away:{spec}"
                    if c.execute(
                        "SELECT 1 FROM life_signals WHERE dedup_key = ? AND consumed_at BETWEEN ? AND ?",
                        (dkey, week_ago, utc_now()),
                    ).fetchone():
                        continue  # he has heard of it, maybe from another one
                    eligible = eligible_by_spec.get(spec) or []
                    if not eligible:
                        continue
                    active_rows = c.execute(
                        "SELECT id, being_id, episode_id FROM life_signals WHERE dedup_key = ? AND consumed_at IS NULL",
                        (dkey,),
                    ).fetchall()
                    # Never queue a second simultaneous alert while any resident already holds an active one.
                    # Only hand over if the existing holder's backup is down and the signal is not reserved in an episode.
                    if any(r["being_id"] in eligible or r["episode_id"] is not None for r in active_rows):
                        continue
                    for stale in active_rows:
                        c.execute("DELETE FROM life_signals WHERE id=? AND consumed_at IS NULL AND episode_id IS NULL", (stale["id"],))
                    self.monitors.record_signal(
                        being_id=eligible[0], category="metric_alert", severity="normal",
                        title=f"Your model {spec} has not answered for a day",
                        summary=f"Another model goes on in its place. Tell your creator of it, and why:\n{wrap_untrusted_external('model', one['said'])}",
                        dedup_key=dkey, cooldown_minutes=7 * 24 * 60,
                    )

    def _daily_copy(self) -> None:
        now = datetime.now(timezone.utc)
        today, last = f"{now:%Y-%m-%d}", self.store.kv_get("last_backup_day")
        if last == today or time.monotonic() < self._backup_from:
            return
        try:
            damaged = self.store.backup(self.config.backups_dir).name.endswith("-damaged.db")
            self.store.kv_set("last_backup_day", today)
            if self.store.kv_get("copies_fail_since"):
                self.store.kv_set("copies_fail_since", "")
                self.monitors._is_over("primary", "daily_copy")
            if damaged and not self.store.kv_get("database_damaged"):  # once, until a copy is sound again
                log.error("The database %s is damaged. `anima doctor` names the newest sound copy.", self.config.db_path)
                self.monitors.record_signal(
                    being_id="primary", category="metric_alert", severity="urgent", title="The database of this home is damaged",
                    summary="The daily copy has found it. All letters and memories are in this database, and it does not get well by itself. "
                            "Tell your creator to run `anima doctor` soon: it names the newest sound copy and says how to go back to it.")
            self.store.kv_set("database_damaged", damaged)
        except Exception as exc:
            self._backup_from = time.monotonic() + 3600  # each attempt fills a disk that is too small
            log.warning("Daily backup failed: %s", exc)
            since = min(self.store.kv_get("copies_fail_since") or today, today)
            with contextlib.suppress(sqlite3.Error):  # on a full disk nothing can be noted either
                self.store.kv_set("copies_fail_since", since)
                if since < f"{now - timedelta(days=1):%Y-%m-%d}":
                    self.monitors.record_signal(
                        being_id="primary", category="metric_alert", severity="normal", title="There are no daily copies of this home any more",
                        summary=f"{f'The last one is from {last}' if last else 'There has never been one'}. Since {since} each attempt has failed: {exc}. "
                                "All letters and memories are in one database, and without a copy they are lost with it. Tell your creator. "
                                "Mostly the disk is full, or the folder for the copies cannot be written.",
                        dedup_key="daily_copy:fails", cooldown_minutes=7 * 24 * 60)

    def _ways(self, being_id: str) -> str:
        """A fingerprint of what her requests depend on: her models with their addresses and keys."""
        roles, ways = self.store.query_one("SELECT model, background_model, fallback_model FROM beings WHERE id = ?", (being_id,)) or {}, []
        for spec in filter(None, roles.values()):
            try:
                ways.append(self.router.way_to(spec))
            except Exception as exc:  # what is wrong with it is told when it is asked
                ways.append((spec, str(exc)))
        return hashlib.sha256(json.dumps(ways, sort_keys=True, default=str).encode()).hexdigest()

    def _try_again_after_a_change(self) -> None:
        """He has chosen another model, or corrected a key or an address. A letter that has failed with the old one does not wait ten minutes any more."""
        for row in self.store.query("SELECT key, value FROM kv WHERE key >= 'failed_with:' AND key < 'failed_with;'"):
            being_id, failed = row["key"].partition(":")[2], json.loads(row["value"])
            if self._ways(being_id) == failed["ways"]:
                continue
            with self.store.tx() as c:
                c.execute("DELETE FROM kv WHERE key = ?", (row["key"],))
                if c.execute("UPDATE beings SET next_wake_at = ? WHERE id = ? AND status = 'sleeping' AND next_wake_at = ?", (utc_now(), being_id, failed["until"])).rowcount:
                    c.execute("UPDATE beings SET wake_requested_at = COALESCE(wake_requested_at, ?) WHERE id = ? AND EXISTS "
                              "(SELECT 1 FROM messages WHERE recipient_id = beings.id AND sender_type = 'creator' AND read_at IS NULL)", (utc_now(), being_id))

    def _due(self) -> list[str]:
        """Everybody whose waking is due, first those who were asked for."""
        self._try_again_after_a_change()
        now, ticks = utc_now(), time.monotonic()
        rows = self.store.query(
            "SELECT id FROM beings "
            "WHERE status IN ('awake','dreaming') OR (status = 'sleeping' AND (wake_requested_at IS NOT NULL OR next_wake_at <= ?)) "
            "ORDER BY CASE WHEN wake_requested_at IS NOT NULL THEN 0 ELSE 1 END, next_wake_at ASC",
            (now,),
        )
        return [row["id"] for row in rows
                if not (rest := self._resting.get(row["id"])) or rest[0] <= ticks or rest[1] <= now]

    def _wake_due(self, results: list[dict[str, Any]]) -> bool:
        """Wake everybody who is due, one after the other. False if the database refuses to save the outcome."""
        for being_id in self._due():
            if self.is_paused() or self._stop_event.is_set():
                break
            result = self.wake_being(being_id, "pending")
            if not result.get("skipped"):
                results.append(result)
                if being_id in self._unsettled:  # avoid another 15 s database wait
                    return False
        return True

    def _wake_due_aside(self) -> None:
        try:
            self._wake_due([])
        except Exception as exc:
            log.exception("Waking those who are due failed: %s", exc)

    def start_daemon(self) -> None:
        """Shared initialization for the UI thread and the headless foreground loop."""
        if self._daemon_started:
            return
        if not self._daemon_lock.acquire():
            raise HomeInUse("Another Anima daemon already owns this home.")
        if time.monotonic() < 120:  # the computer itself has just started
            self._network_from = time.monotonic() + 20
        try:
            with although_the_disk_is_full():
                self.subagents.recover_orphaned_tasks()
                self.cli_agents.sweep()
            self.subagents.deliver_pending_notices()
            self.approvals.recover_legacy_notices()
            self.approvals.deliver_pending_notices()
            # A separate CLI process can still own a live wake. Only recover
            # abandoned work, and let step_once respect the home pause flag.
            for row in self.store.query("SELECT id FROM beings WHERE status IN ('awake', 'dreaming')"):
                bid = row["id"]
                lock = self._lock_for(bid)
                if not lock.acquire():
                    continue
                try:
                    with although_the_disk_is_full():  # her next waking does it, too
                        self._recover_abandoned_wake(bid)
                        self.monitors.dismiss_disabled_prompts(locked_being=bid)
                finally:
                    lock.release()
            self._leave_letters_on_the_page(service=True)
            self.follow_federation_settings(retry=True)
            self._daemon_started = True
        except BaseException:
            self._daemon_lock.release()
            raise

    def start_background(self, *, interval: float = 4.0) -> None:
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self.start_daemon()
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                self.pulse(wait=False)
                self._stop_event.wait(interval)

        self._bg_thread = threading.Thread(target=_loop, name="anima-pulse", daemon=True)
        self._bg_thread.start()

    def follow_federation_settings(self, *, retry: bool = False) -> None:
        """Start, move or stop the listener if its settings have changed, maybe by hand or in another process."""
        cfg = self.config
        settings = (self.federation.can_listen(), cfg.federation_listen_host, cfg.federation_listen_port)
        if settings != self._federation_settings:
            self._federation_settings = settings
            self.federation.stop_server()
        elif not retry and time.monotonic() < self._federation_retry:  # an address may appear later, like that of a VPN
            return
        self._federation_retry = time.monotonic() + 60
        self.federation.start_server()  # does nothing if it runs already, or if federation is off

    def _look_at_the_clock(self) -> bool:
        """False while the network of a computer that has just woken up is probably still missing."""
        wall, ticks = time.time(), time.monotonic()  # the second one stands still while a computer sleeps
        ahead = (wall - self._clock[0]) - (ticks - self._clock[1])
        if ahead > 60:
            self._network_from = ticks + 20
        elif ahead < -60:  # it was fast and has been set right, so everybody would sleep as much longer
            def earlier(stamp: str) -> str:
                return (datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(seconds=ahead)).isoformat(timespec="seconds")

            with self.store.tx() as c:
                for row in self.store.query(  # only those who went to sleep by the wrong clock
                    "SELECT id, next_wake_at, state FROM beings WHERE next_wake_at IS NOT NULL AND (last_wake_at > ? OR EXISTS "
                    "(SELECT 1 FROM episodes e WHERE e.being_id = beings.id AND e.ended_at > ?))", (utc_now(), utc_now()),
                ):
                    state = json.loads(row["state"])
                    alarm = state.get("alarm") or ""
                    # A time on the clock was right from the start, and so was an hour that she had chosen before the clock ran fast.
                    right = bool(alarm) and "alarm_set_at" in state and state["alarm_set_at"] <= utc_now()

                    def moved(stamp: str, alarm: str = alarm, right: bool = right) -> str:
                        return stamp if right and abs(datetime.fromisoformat(stamp) - datetime.fromisoformat(alarm)) <= timedelta(seconds=2) else earlier(stamp)

                    state.update(alarm=alarm and moved(alarm), plan_until={plan: moved(hour) for plan, hour in (state.get("plan_until") or {}).items()})
                    c.execute("UPDATE beings SET next_wake_at = ?, state = ? WHERE id = ?",
                              (moved(row["next_wake_at"]), json.dumps(state, ensure_ascii=False), row["id"]))
                    if retry := self.store.kv_get(f"signal_retry:{row['id']}"):
                        self.store.kv_set(f"signal_retry:{row['id']}", {key: stamp and moved(stamp) for key, stamp in retry.items()})
        self._clock = wall, ticks
        # Nobody sleeps longer than three days. So the clock was wrong when the home was closed, and has been set right since.
        # Or it is wrong now: a computer whose clock battery is empty starts years ago, until it has asked a time server.
        too_late = (datetime.now(timezone.utc) + timedelta(hours=max(73, self.config.default_sleep_hours + 1))).isoformat(timespec="seconds")
        if ticks - self._opened > 600 and self.store.query_one("SELECT 1 FROM beings WHERE next_wake_at > ? LIMIT 1", (too_late,)):
            with self.store.tx() as c:
                c.execute("UPDATE beings SET next_wake_at = ?, state = json_set(state, '$.alarm', '', '$.plan_until', json('{}')) WHERE next_wake_at > ?", (utc_now(), too_late))
        return ticks >= self._network_from

    def pulse(self, *, wait: bool = True) -> None:
        """One heartbeat: apply settings another process saved, then `step_once`. Logs errors instead of raising.

        Without `wait`, wakings run in a thread of their own, those by the timer one after the other. A resident can work
        for half an hour, and the calendars, the mail and the reminders of everybody else must not stand still meanwhile.
        Whoever has chosen her hour herself is woken beside the others: she may have promised something for it.
        """
        try:
            self.config.refresh()
            if self._daemon_started:
                self.follow_federation_settings()
            if self._look_at_the_clock() and self._settle():
                self.step_once(wake=wait)
                due = [] if wait or self.is_paused() else self._due()
                if due and self._waker and self._waker.is_alive():
                    # A letter or an urgent reminder must not wait until somebody else has finished her waking. But the daily
                    # briefing comes to all at the same minute, and a local model answers them one after the other anyway.
                    for being_id in due:
                        her = self.store.query_one("SELECT state FROM beings WHERE id = ? AND status = 'sleeping'", (being_id,))
                        if her and "" < json.loads(her["state"]).get("alarm", "") <= utc_now() or self.store.query_one(
                            "SELECT 1 FROM beings WHERE id = ? AND status = 'sleeping' AND wake_requested_at IS NOT NULL", (being_id,),
                        ) and (self._pending_trigger(being_id) not in ("briefing", "life_checkin") or self.store.query_one(
                            "SELECT 1 FROM life_signals WHERE being_id = ? AND severity = 'urgent' AND consumed_at IS NULL "
                            "AND category NOT IN ('briefing', 'life_checkin')", (being_id,),
                        )):
                            self.wake_being_async(being_id, "pending")
                elif due:
                    self._waker = threading.Thread(target=self._wake_due_aside, name="anima-waker", daemon=True)
                    self._waker.start()
        except Exception as exc:
            log.exception("Background pulse error: %s", exc)

    def stop_background(self) -> None:
        self._stop_event.set()
        for thread in (self._bg_thread, self._waker):
            if thread and thread.is_alive():
                thread.join(timeout=3.0)
        self.federation.stop_server()
        if self._daemon_started:
            self._daemon_lock.release()
            self._daemon_started = False
