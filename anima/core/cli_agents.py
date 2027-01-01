"""Hand a task to another agent CLI (Claude Code, Codex, Antigravity, Qwen Code, OpenCode) as a process of its own.

Off until the creator names the CLIs that may be used, and only with Server Mode:
- Each task has a folder in the room of the resident: the task, the work, the log and the report
- A keeper process watches over the CLI: time limit, cancellation, size of the output, and the end of what the CLI has started
- The keeper holds the lock of the task and writes the outcome into the database itself, so a crash of the home loses no report
- The CLI gets a small environment without the keys of the home, and its words are marked as those of a stranger
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Iterator

from ..config import Config
from ..store import Store, utc_now
from ..tools.connectors import wrap_untrusted_external
from ..tools.documents import write_private_bytes
from ..tools.server import _family, _signal
from ..tools.web import redact_known_secrets
from . import agent_profiles
from .being import BeingRoom
from .tasks import TaskContinuityManager

if TYPE_CHECKING:
    from .world import World

log = logging.getLogger("anima.cli_agents")

FOLDER = "cli_tasks"
MAX_GOAL_CHARS = 100_000
MAX_ANSWER_BYTES = 400_000
MAX_LOG_BYTES = 2_000_000
MAX_COPIED_BYTES = 50_000_000
MAX_COPIED_FILES = 2000
_MARK = "ANIMA_CLI_TASK"  # stands in the environment of all that a task starts, so that it is found again even in another process group
_CUT_OFF = "It was cut off, because the service or the computer was stopped."
_IN_FILE = "Carry out the task that is written in the file TASK.md of this folder."
_INPUT_CONFLICT = "Two inputs have the same name in the task folder. Name the folders that hold them instead."


@dataclass(frozen=True)
class AgentCLI:
    title: str
    program: str
    limited: tuple[str, ...]  # writes only in its own folder. Empty if the CLI has no such mode
    full: tuple[str, ...]
    sign_in: str
    stdin: bool = True  # otherwise the task lies in its folder as TASK.md


# From the documentation and `--help` of each CLI in December 2026. None of them gets a flag here that lets it go on with another model.
AGENTS = {
    "claude": AgentCLI(
        "Claude Code", "claude",
        ("-p", "--output-format", "text", "--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits"),
        ("-p", "--output-format", "text", "--dangerously-skip-permissions"),
        "`claude`, or `claude setup-token` for a server",
    ),
    "codex": AgentCLI(
        "Codex", "codex",
        ("exec", "--sandbox", "workspace-write", "--ignore-user-config", "--skip-git-repo-check", "--ephemeral", "--color", "never", "-"),
        ("exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check", "--ephemeral", "--color", "never", "-"),
        "`codex login --device-auth`",
    ),
    "agy": AgentCLI(
        "Antigravity", "agy",
        ("--no-server", "--sandbox", "--mode", "accept-edits", "--print", _IN_FILE),
        ("--no-server", "--dangerously-skip-permissions", "--print", _IN_FILE),
        "`agy login --no-browser`", stdin=False,
    ),
    "qwen": AgentCLI(
        "Qwen Code", "qwen",
        ("--safe-mode", "--approval-mode", "auto-edit", "--output-format", "text"),
        ("--approval-mode", "yolo", "--output-format", "text"),
        "a key in `~/.qwen/settings.json`",
    ),
    "opencode": AgentCLI(
        "OpenCode", "opencode", (), ("run", "--standalone", "--auto", _IN_FILE),
        "`opencode auth login`", stdin=False,
    ),
}

_LIMIT_RE = re.compile(r"(?i)\b(?:usage|rate|session|weekly|request|token)[ _-]?limit|limit (?:was |is |has been )?(?:reached|exceeded)|hit your .{0,30}limit|quota|\b429\b|insufficient (?:credit|balance)")
_SIGN_IN_RE = re.compile(r"(?i)not (?:logged|signed) in|please (?:run )?.{0,20}(?:log ?in|sign ?in)|\b401\b|unauthori[sz]ed|invalid (?:api key|authentication)|no auth|authentication (?:failed|required|error)")


def why_not(config: Any, name: str, *, running: bool = False) -> str:
    """Why this CLI may not be used, or nothing."""
    agent = AGENTS.get(name)
    if agent is None:
        return f"There is no agent CLI '{name[:40]}' here, only {', '.join(AGENTS)}."
    if os.name == "nt":
        return "Agent CLIs are not available on Windows."
    if not config.server_mode:
        return "Server Mode is disabled in config."
    if name not in config.cli_agents:
        return f"Your creator has not allowed {agent.title}. They can with `anima cli-agents allow {name}`."
    if not agent.limited and name not in config.cli_agents_full_access:
        return f"{agent.title} has no mode that limits it to its folder, so your creator has to allow it with `anima cli-agents allow {name} --full-access`."
    try:
        info = agent_profiles.account(config.home, name)
        if info["mode"] == "off" or (not running and agent_profiles.signed_out(agent_profiles.root(config.home, name), info)):
            return f"Sign in to {agent.title} in Settings first."
    except (OSError, ValueError, TypeError):
        return "Check this agent's account in Settings."
    return ""


def installed(agent: AgentCLI, home: Path | None = None) -> str:
    if home is not None:
        return agent_profiles.program(home, agent.program)
    return shutil.which(agent.program) or ""


def _environment(config: Any, mark: str, agent: str = "") -> dict[str, str]:
    """HOME lets the CLI find its own sign-in. Of the keys of the home it gets only those that the creator names."""
    if agent and (private := agent_profiles.managed_env(config.home, agent)) is not None:
        return {**private, _MARK: mark}
    return {**agent_profiles.host_env(config), _MARK: mark}


def _files_to_copy(room: BeingRoom, names: list[str]) -> Iterator[tuple[Path, Path]]:
    """Each file with the name that it gets. Links are left out, and in a folder hidden files: a CLI would take its settings and hooks from there."""
    for name in names:
        source = room._safe_path(str(name).strip().removeprefix("room/"))
        if source == room.root or not source.exists():
            raise ValueError(f"There is no file or folder '{str(name)[:200]}' in your room.")
        if source.is_file():
            yield source, Path(source.name)
            continue
        for folder, inside, files in os.walk(source):
            inside[:] = sorted(one for one in inside if not one.startswith("."))
            for one in sorted(files):
                path = Path(folder, one)
                if not one.startswith(".") and not path.is_symlink() and path.is_file():
                    yield path, path.relative_to(source.parent)


class CliAgentRunner:
    """Starts the keepers, and settles the tasks of those that were killed. What a keeper does stands below."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.store: Store = world.store

    def start(
        self, *, being_id: str, agent: str, goal: str, files: list[str] | None = None, minutes: float | None = None,
        parent_episode_id: int | None = None, parent_task_id: int | None = None, notify_when_done: bool = False,
    ) -> dict[str, Any]:
        config, name, text = self.world.config, str(agent or "").strip().lower(), str(goal or "").strip()
        config.refresh()
        if problem := why_not(config, name):
            return {"ok": False, "error": problem}
        if not installed(AGENTS[name], config.home):
            return {"ok": False, "error": f"`{AGENTS[name].program}` is not installed here, or not in the PATH of the home."}
        if not text or len(text) > MAX_GOAL_CHARS:
            raise ValueError(f"A task needs a goal of 1 to {MAX_GOAL_CHARS:,} characters. For more, name a file of your room in `files`.")
        most = max(1.0, float(config.cli_agents_minutes or 30))
        bound = max(1.0, min(float(minutes or most), most))
        copies = list(_files_to_copy(room := BeingRoom(config.rooms_dir, being_id), files or []))
        if len(copies) > MAX_COPIED_FILES or sum(source.stat().st_size for source, _ in copies) > MAX_COPIED_BYTES:
            raise ValueError(f"These are more than {MAX_COPIED_FILES} files or {MAX_COPIED_BYTES // 1_000_000} MB. Name only what the task needs.")
        copies = list(dict.fromkeys(copies))
        if len({target for _, target in copies}) < len(copies):
            raise ValueError(_INPUT_CONFLICT)

        asked = hashlib.sha256(json.dumps([text, files or []]).encode()).hexdigest()  # `goal` in the database holds only the beginning
        shown = text if len(text) <= 1200 else text[:1199] + "…"
        slot = lock = None
        continuity = TaskContinuityManager(self.store)
        try:
            with agent_profiles.session_guard(config.home, name, shared=True), self.store.tx() as c:
                if agent_profiles.shared_login(name) and (problem := why_not(config, name)):
                    return {"ok": False, "error": problem}
                for same in c.execute("SELECT id FROM background_tasks WHERE being_id=? AND mode='cli' AND model=? AND goal=? AND status IN ('queued','running')",
                                      (being_id, name, shown)).fetchall():
                    if (self.store.kv_get(f"cli_agent:{same['id']}") or {}).get("asked") == asked:
                        continuity.attach_parent(being_id, parent_task_id, same["id"], "cli_agent")
                        # As with background_task, a later request can opt into
                        # a wake without losing an earlier request for one.
                        if notify_when_done:
                            c.execute("UPDATE background_tasks SET notify_when_done=1 WHERE id=?", (same["id"],))
                        return {"ok": True, "id": same["id"], "status": "running",
                                "note": "This very task runs already, so it was not started once more."
                                        + " It wakes you when it is done." * bool(notify_when_done)}
                limit = max(1, int(config.cli_agents_max_concurrent or 1))
                slot = self.world.reserve_task_slot(limit, kind="cli")
                if slot is None:
                    return {"ok": False, "error": f"{limit} agent CLIs run in this home already, which is the most. Try again when one has finished."}
                task_id = int(c.execute(
                    "INSERT INTO background_tasks(being_id, parent_episode_id, goal, mode, status, model, max_steps, notify_when_done, started_at) "
                    "VALUES (?, ?, ?, 'cli', 'queued', ?, 0, ?, ?)", (being_id, parent_episode_id, shown, name, int(notify_when_done), utc_now()),
                ).lastrowid)
                continuity.attach_parent(being_id, parent_task_id, task_id, "cli_agent")
                lock = self.world.task_lock(task_id)
                if not lock.acquire():
                    lock = None
                    raise RuntimeError(f"Task #{task_id} is already owned.")
                job = {"folder": f"{FOLDER}/{task_id}_{name}", "mark": f"{task_id}-{uuid.uuid4().hex}", "minutes": bound, "asked": asked}
                # Single input files are copied by basename. Keep a supplied
                # TASK.md (or a directory of that name) intact on every OS.
                if not AGENTS[name].stdin and any(target.parts[0].casefold() == "task.md" for _, target in copies):
                    job["instructions"] = f"TASK-{uuid.uuid4().hex}.md"
                if os.path.lexists(room.root / job["folder"]):  # the database has gone back to a daily copy, and counts from there
                    job["folder"] += f"_{uuid.uuid4().hex[:8]}"
                self.store.kv_set(f"cli_agent:{task_id}", job)
            try:
                keeper = self._launch(room, task_id, name, text, copies, job, (slot.fileno(), lock.fileno()))
            except BaseException as exc:
                with self.store.tx() as c:
                    c.execute("UPDATE background_tasks SET status='failed', ended_at=?, error=? WHERE id=? AND status='queued'",
                              (utc_now(), str(exc)[:500], task_id))
                    continuity.finish_native_job(c, task_id)
                    c.execute("DELETE FROM kv WHERE key=?", (f"cli_agent:{task_id}",))
                raise
        except agent_profiles.SessionBusy:
            return {"ok": False, "error": "Agent setup is in progress. Try again when it finishes."}
        finally:  # after launch the keeper owns both locks
            for held in (slot, lock):
                if held is not None:
                    held.release()
        self.world.publish("subagent_updated", {"id": task_id, "being_id": being_id, "status": "queued", "goal": shown[:140]})
        threading.Thread(target=self._await, args=(keeper, task_id, being_id), name=f"anima-cli-{task_id}", daemon=True).start()
        return {"ok": True, "id": task_id, "status": "queued", "folder": job["folder"], "minutes": bound,
                "note": "It works on while you do something else or sleep. " + ("You are woken when it has finished." if notify_when_done else "Its report waits for your next waking.")}

    def _launch(self, room: BeingRoom, task_id: int, name: str, text: str, copies: list[tuple[Path, Path]], job: dict[str, Any],
                held: tuple[int, int]) -> subprocess.Popen[bytes]:
        if (room.root / FOLDER).is_symlink():
            raise ValueError("Invalid task folder")
        folder = room.root / job["folder"]
        work = folder / "work"
        work.mkdir(parents=True)
        folder.chmod(0o700)
        for source, target in copies:
            dest = work / target
            # Only the destination filesystem knows which spellings coincide.
            # Never let a copy replace another file or land inside a directory.
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with source.open("rb") as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
            except (FileExistsError, IsADirectoryError, NotADirectoryError) as exc:
                raise ValueError(_INPUT_CONFLICT) from exc
            shutil.copymode(source, dest)
        write_private_bytes(folder / "goal.md", text.encode("utf-8", "replace"), exclusive=True)
        if not AGENTS[name].stdin:
            write_private_bytes(work / job.get("instructions", "TASK.md"), text.encode("utf-8", "replace"), exclusive=True)
        if not os.path.lexists(work / ".env"):  # Qwen Code looks for one upwards, and would find that of the home with all its keys
            write_private_bytes(work / ".env", b"")
        write_private_bytes(folder / "answer.txt", b"", exclusive=True)
        write_private_bytes(folder / "log.txt", b"", exclusive=True)
        slot_fd, _ = held
        with (folder / "log.txt").open("ab") as errors:
            return subprocess.Popen(
                [sys.executable, "-m", "anima.core.cli_agents", str(self.world.config.home), str(task_id), str(slot_fd)],
                cwd=Path(__file__).resolve().parents[2], env=_environment(self.world.config, job["mark"], name), pass_fds=held,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True,
            )

    def _await(self, keeper: subprocess.Popen[bytes], task_id: int, being_id: str) -> None:
        """Tell of the outcome at once. If this process ends before, the heartbeat does it."""
        keeper.wait()
        with contextlib.suppress(Exception):  # the home may be closed by now
            self.world.subagents.deliver_pending_notices()
            self.world.publish("subagent_updated", {"id": task_id, "being_id": being_id})

    def sweep(self) -> None:
        """Settle the tasks whose keeper was killed: end what it has left running, and keep what the CLI has said so far."""
        for row in self.store.query("SELECT key, value FROM kv WHERE key >= 'cli_agent:' AND key < 'cli_agent;'"):
            task_id = int(row["key"].partition(":")[2])
            lock = self.world.task_lock(task_id)
            if not lock.acquire():
                continue
            try:
                if self.store.kv_get(row["key"]):  # its keeper may have finished just now
                    _end_all(json.loads(row["value"])["mark"])
                    _finish(self.store, self.world.config, task_id, "interrupted", "It was cut off by a restart or a crash.")
            except sqlite3.Error:
                raise
            except Exception:  # must not keep the home from starting, nor the other tasks from being settled
                log.warning("Task #%s could not be settled", task_id, exc_info=True)
            finally:
                lock.release()
                lock.path.unlink(missing_ok=True)

    def interrupt_all(self) -> None:
        """The service stops. Each keeper sees this in the database, ends its CLI and adds what there is of a report."""
        with self.store.tx() as c:
            for row in c.execute("SELECT id FROM background_tasks WHERE mode='cli' AND status IN ('queued','running')").fetchall():
                self.world.subagents._interrupt(c, row["id"], "Interrupted by service shutdown")

    def overview(self) -> str:
        config, lines = self.world.config, []
        for name, agent in AGENTS.items():
            if name in config.cli_agents:
                state = why_not(config, name) or ("not installed" if not installed(agent, config.home) else "full access to this account" if name in config.cli_agents_full_access
                                                  else "writes only in the folder of its task")
                lines.append(f"- {name} ({agent.title}): {state}")
        return "\n".join(lines)


# ---- The keeper, a process of its own ----


class _Kept(threading.Thread):
    """Writes what a CLI says into a file at once, so that a crash does not lose it. Of too much it keeps the beginning and the end."""

    def __init__(self, pipe: BinaryIO, file: Path, most: int, secret: bytes = b"") -> None:
        super().__init__(daemon=True)
        self.pipe, self.file, self.most = pipe, file, most
        self.secret = secret

    def _parts(self) -> Iterator[bytes]:
        # Keep a partial match across pipe reads. Never write the agent key to a room.
        tail = b""
        while part := self.pipe.read(65_536):
            if not self.secret:
                yield part
                continue
            data = (tail + part).replace(self.secret, b"[redacted]")
            cut = max(0, len(data) - len(self.secret) + 1)
            yield data[:cut]
            tail = data[cut:]
        if tail:
            yield tail

    def run(self) -> None:
        room, last, left_out = self.most * 2 // 3, bytearray(), 0
        with self.pipe, self.file.open("ab", buffering=0) as out:
            for part in self._parts():
                out.write(part[:room])
                last += part[room:]
                room -= min(room, len(part))
                over = max(0, len(last) - self.most // 3)
                left_out += over
                del last[:over]
            if left_out:
                out.write(f"\n[... {left_out:,} bytes are left out here ...]\n".encode())
            out.write(last)


def _marked(mark: str) -> list[int]:
    """All processes of a task but this one."""
    needle, found = f"{_MARK}={mark}", []
    if os.path.isdir("/proc/self"):
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                with contextlib.suppress(OSError):  # gone, or of another user
                    if needle.encode() in Path("/proc", entry, "environ").read_bytes().split(b"\0"):
                        found.append(int(entry))
    else:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            listing = subprocess.run(["ps", "-A", "-E", "-ww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=10).stdout
            found = [int(line.split(None, 1)[0]) for line in listing.splitlines() if needle in line.split()]
    return [pid for pid in found if pid != os.getpid()]


def _end_all(mark: str, leader: subprocess.Popen[bytes] | None = None) -> bool:
    """End everything that a task has started, first politely. False if something is still there."""
    # The CLI starts its own session. Its group outlives the leader when
    # a child is still writing, even if ps is unavailable. Never reuse a
    # saved group ID after a restart. The marker covers separate sessions.
    group = leader.pid if leader is not None else None

    def group_alive() -> bool:
        if group is None:
            return False
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def left() -> set[int]:
        running = leader is not None and leader.poll() is None
        return set(_family([leader.pid]) if running else ()) | set(_marked(mark))

    for sig, patience in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
        until, told, signalled_group = time.monotonic() + patience, set(), False
        while True:
            # Find descendants before stopping the parent so those already
            # in another session can still be identified by their ancestry.
            pids = left()
            alive = group_alive()
            if not pids and not alive:
                return True
            if alive and not signalled_group:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(group, sig)
                    signalled_group = True
            for pid in pids - told:
                told.add(pid)
                with contextlib.suppress(ProcessLookupError):
                    if not signalled_group or os.getpgid(pid) != group:
                        _signal(pid, sig)
            if time.monotonic() > until:
                break
            time.sleep(0.1)
    return not left() and not group_alive()


def _said(file: Path) -> str:
    try:
        text = file.read_bytes().decode("utf-8", "replace")
    except OSError:
        return ""
    return redact_known_secrets(re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text).replace("\r\n", "\n").replace("\r", "\n")).strip()


def _finish(store: Store, config: Any, task_id: int, status: str, error: str, *, slot_fd: int | None = None) -> None:
    """Write the report, and then the outcome with its notice in one step. A task that was stopped meanwhile keeps its status."""
    task, job = store.query_one("SELECT * FROM background_tasks WHERE id=?", (task_id,)), store.kv_get(f"cli_agent:{task_id}")
    folder, agent = BeingRoom(config.rooms_dir, task["being_id"]).root / job["folder"], AGENTS[task["model"]]
    source, answer, journal = f"cli:{task['model']}", _said(folder / "answer.txt"), _said(folder / "log.txt")
    if task["status"] == "interrupted":
        status, error = "interrupted", task["error"] or _CUT_OFF
    outcome = f"{agent.title} has finished." if status == "done" else error
    words = answer or journal[-3000:]
    report = f"{job['folder']}/report.md"
    head = f"# Task #{task_id} for {agent.title}\n{outcome}\nEnded: {utc_now()}\nWhat it has made lies in `work/`, and `log.txt` holds what it said meanwhile.\n\n"
    try:
        (folder / "report.md").unlink(missing_ok=True)  # of a keeper that was killed before it could write the outcome
        write_private_bytes(folder / "report.md", (head + wrap_untrusted_external(source, words or "(nothing)") + "\n").encode("utf-8", "replace"), exclusive=True)
        where = f"[Full report: `{report}`. What it has made lies in `{job['folder']}/work/`.]"
    except OSError as exc:
        report, where = "", f"[The report could not be saved in your room: {exc.strerror}.]"
    # An error is mostly told at the end, an answer at the beginning.
    part = words if len(words) <= 1100 else words[:1100].rstrip() + "…" if status == "done" else "…" + words[-600:].lstrip()
    summary = "\n".join(filter(None, (outcome, part and wrap_untrusted_external(source, part), where)))
    with store.tx() as c:
        claimed = c.execute("UPDATE background_tasks SET status=?, error=?, ended_at=? WHERE id=? AND status IN ('queued','running')",
                            (status, "" if status == "done" else error, utc_now(), task_id)).rowcount
        c.execute("UPDATE background_tasks SET result_summary=? WHERE id=?", (summary, task_id))
        TaskContinuityManager(store).finish_native_job(c, task_id)
        if claimed:
            c.execute("INSERT INTO pending_task_notices(task_id, report_path) VALUES (?, ?)", (task_id, report))
        else:
            c.execute("UPDATE pending_task_notices SET report_path=? WHERE task_id=?", (report, task_id))
        c.execute("DELETE FROM kv WHERE key=?", (f"cli_agent:{task_id}",))
        if slot_fd is not None:
            import fcntl
            # Admission takes the same SQLite write lock. Release the shared
            # slot before COMMIT makes the result visible, keeping task ownership.
            try:
                fcntl.flock(slot_fd, fcntl.LOCK_UN)
            except OSError:
                # Preserve the report even if release has to wait for process exit.
                log.warning("Task #%s could not release its slot early", task_id, exc_info=True)


def _what_went_wrong(agent: AgentCLI, code: int, answer: str, journal: str) -> str:
    """In words of the home, as the resident has to know what to do now."""
    end = f"{answer[-2000:]}\n{journal[-4000:]}"
    if _LIMIT_RE.search(end):
        return f"{agent.title} seems to have used up its limit. The task is not done, and no other model was asked in its place."
    if _SIGN_IN_RE.search(end):
        return f"{agent.title} seems not to be signed in. The task is not done. Your creator can sign it in as the user of the home: {agent.sign_in}."
    return f"{agent.title} ended with exit code {code}." if code else f"{agent.title} ended without an answer."


def _run(config: Config, store: Store, task: dict[str, Any], job: dict[str, Any], asked_to_stop: threading.Event) -> tuple[str, str]:
    """Run the CLI to its end. Returns the status of the task and what went wrong."""
    task_id, name = task["id"], task["model"]
    agent, folder = AGENTS[name], BeingRoom(config.rooms_dir, task["being_id"]).root / job["folder"]
    with store.tx() as c:
        if not c.execute("UPDATE background_tasks SET status='running' WHERE id=? AND status='queued'", (task_id,)).rowcount:
            return "cancelled", "It was stopped before it began."
    if problem := why_not(config, name):
        return "cancelled", problem
    full_access = name in config.cli_agents_full_access
    options = agent.full if full_access else agent.limited
    if not agent.stdin and "instructions" in job:
        options = tuple(arg.replace("TASK.md", job["instructions"]) if arg == _IN_FILE else arg for arg in options)
    program = installed(agent, config.home)
    if not program:
        return "failed", f"{agent.title} is no longer installed."
    env = dict(os.environ)
    key_name = env.pop("ANIMA_AGENT_KEY_NAME", "")
    secret = env.get(key_name, "").encode() if key_name in agent_profiles.KEYS.get(name, {}).values() else b""
    model = env.pop("ANIMA_AGENT_MODEL", "")
    info = agent_profiles.account(config.home, name)
    options = agent_profiles.cli_args(name, info, options)
    if name == "agy" and info.get("profile"):
        # Some official builds have no server mode and reject --no-server.
        profile = agent_profiles.root(config.home, name) / info["profile"]
        help_text = subprocess.run([program, "--help"], cwd=profile, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10).stdout
        if b"--sandbox" in help_text and b"--no-server" not in help_text:
            options = tuple(flag for flag in options if flag != "--no-server")
    if name == "opencode":
        # npm v1 runs locally by default and rejects v2's private-server flag.
        # Do not retry a task to detect the version, or pass its key to the probe.
        version = subprocess.run([program, "--version"], cwd=folder / "work", env=agent_profiles.clean_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=10, umask=0o077)
        if not version.returncode and re.fullmatch(rb"(?:opencode )?v?1\.\d+\.\d+", version.stdout.strip()):
            options = tuple(flag for flag in options if flag != "--standalone")
        if model:
            options = (*options[:-1], "--model", model, options[-1])
    if name == "qwen" and secret:
        options = (*options, "--auth-type", "openai", "--model", env["OPENAI_MODEL"])

    def revoked() -> bool:
        return bool(why_not(config, name, running=True)) or (full_access and name not in config.cli_agents_full_access)

    # A CLI probe can take several seconds. Never start the task on stale approval.
    config.refresh()
    if asked_to_stop.is_set():
        return "interrupted", _CUT_OFF
    if revoked() or not store.query_one("SELECT 1 FROM background_tasks WHERE id=? AND status='running'", (task_id,)):
        return "cancelled", "It was stopped before it began."
    with (folder / "goal.md").open("rb") if agent.stdin else open(os.devnull, "rb") as goal:
        cli = subprocess.Popen([program, *options], env=env, cwd=folder / "work", stdin=goal,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, start_new_session=True, umask=0o077)
    readers = [_Kept(cli.stdout, folder / "answer.txt", MAX_ANSWER_BYTES, secret), _Kept(cli.stderr, folder / "log.txt", MAX_LOG_BYTES, secret)]
    for reader in readers:
        reader.start()
    until, ended = time.monotonic() + 60 * job["minutes"], None
    while ended is None and cli.poll() is None:
        asked_to_stop.wait(0.5)
        if asked_to_stop.is_set():
            ended = "interrupted", _CUT_OFF
        elif time.monotonic() > until:
            ended = "failed", f"{agent.title} was stopped after {job['minutes']:g} minutes, the most that it had. What it has done until then is in its folder."
        else:
            with contextlib.suppress(sqlite3.OperationalError):  # locked, so ask again
                config.refresh()
                if not store.query_one("SELECT 1 FROM background_tasks WHERE id=? AND status='running'", (task_id,)):
                    ended = "cancelled", "It was stopped."
                elif revoked():
                    ended = "cancelled", f"Your creator has switched off {agent.title}."
    gone = _end_all(job["mark"], cli)  # also what a finished CLI has left in the background
    for reader in readers:
        reader.join(5.0)
    if ended is None and cli.returncode and asked_to_stop.is_set():  # systemd tells both at the same moment
        ended = "interrupted", _CUT_OFF
    if ended is None:
        answer, journal = _said(folder / "answer.txt"), _said(folder / "log.txt")
        ended = ("done", "") if cli.returncode == 0 and answer else ("failed", _what_went_wrong(agent, cli.returncode, answer, journal))
    if not gone:
        status = "failed" if ended[0] == "done" else ended[0]
        return status, f"{ended[1]} Something of it still runs and could not be stopped.".strip()
    return ended


def keep(home: str, task_id: int, slot_fd: int | None = None) -> None:
    asked_to_stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: asked_to_stop.set())
    config = Config.load(home, agent_policy_only=True)
    store = Store(config.db_path)
    try:
        task, job = store.query_one("SELECT * FROM background_tasks WHERE id=?", (task_id,)), store.kv_get(f"cli_agent:{task_id}")
        try:
            name = task["model"]
            info = agent_profiles.account(config.home, name)
            folder = agent_profiles.root(config.home, name) / info.get("profile", "")
            with agent_profiles.watch_storage(name, folder, info):
                status, error = _run(config, store, task, job, asked_to_stop)
        except Exception as exc:
            log.exception("Task #%s failed", task_id)
            _end_all(job["mark"])
            status, error = "failed", f"{type(exc).__name__}: {exc}"
        _finish(store, config, task_id, status, error, slot_fd=slot_fd)
        (config.home / f".task-{task_id}.lock").unlink(missing_ok=True)
    finally:
        store.close()


if __name__ == "__main__":
    # A launcher still running during an upgrade may omit the slot descriptor.
    keep(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else None)
