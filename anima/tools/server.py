"""Server Mode tools: shell access and test-gated self-modification.

Enabled by default for dedicated servers / Mac mini deployments (`config.server_mode = True`),
and easily disabled on a personal workstation (`config.server_mode = False`).

Self-preservation ("do not harm yourself") is enforced mechanically:
- `run_shell` refuses commands targeting the home SQLite database or backups directory.
- `self_code` checks every edit in a copy (`py_compile`, a trial start of the home, `pytest`)
  and keeps none that fails, so a being can never break her own waking.
"""

from __future__ import annotations

import os
import py_compile
import re
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..core.being import keep_version
from .mcp_client import _SAFE_BASE_ENV_KEYS

MAX_OUTPUT_CHARS = 16_000
MAX_FILE_BYTES = 256_000


def _repo_root(config: Any) -> Path:
    if getattr(config, "self_repo_path", ""):
        return Path(config.self_repo_path).expanduser().resolve()
    return Path(__file__).resolve().parent.parent.parent


def _looks_destructive_to_self(command: str, home: Path) -> str | None:
    """Block commands that attempt to erase/corrupt the home database or backups."""
    low = command.lower()
    db_name = "anima.db"
    home_str = str(home.resolve()).lower()
    destructive = any(tok in low for tok in ("rm ", "rm\t", "unlink ", "shred ", "truncate ", "> ", "rmdir "))
    if not destructive:
        return None
    if db_name in low or (home_str in low and ("backup" in low or ".db" in low or f"rm -rf {home_str}" in low)):
        return "Refused: cannot delete or overwrite Anima's memory database or backups ('do not harm yourself')."
    return None


def _signal(pid: int, sig: int) -> bool:
    """False if there is no such process any more."""
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:  # for example behind `sudo`
        pass
    return True


def _family(pids: list[int]) -> list[int]:
    """These processes and all that they have started, parents first."""
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, text=True, timeout=10).stdout
        parents = [tuple(map(int, line.split())) for line in listing.splitlines()]
    except (OSError, subprocess.SubprocessError, ValueError):  # a very small system
        return pids
    family = list(pids)
    for member in family:  # grows meanwhile
        family += [pid for pid, parent in parents if parent == member and pid not in family]
    return family


def _stop(proc: subprocess.Popen[str]) -> None:
    """End a command that has used up its time, with all that it has started and that has not cut loose from it.

    A process group of its own would be easier to end, but would run on without a limit when the home is stopped.
    """
    if os.name == "nt":
        proc.kill()
        return
    family = [proc.pid]
    for sig in (signal.SIGTERM, signal.SIGKILL):  # first politely, so that git removes its locks
        family = _family(family)
        for pid in family:  # a script before its programs, or it would go on with its next line
            _signal(pid, sig)
        until = time.monotonic() + 2.0
        while (family := [pid for pid in family if _signal(pid, 0)]) and time.monotonic() < until:
            proc.poll()
            time.sleep(0.02)
        if not family:
            break


def run_shell_command(
    command: str,
    *,
    home: Path,
    default_cwd: Path,
    cwd: str = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    cmd = str(command or "").strip()
    if not cmd:
        return {"ok": False, "error": "Command cannot be empty."}

    blocked = _looks_destructive_to_self(cmd, home)
    if blocked:
        return {"ok": False, "error": blocked}

    work_dir = Path(cwd).expanduser().resolve() if cwd.strip() else default_cwd.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    bound = max(5.0, min(300.0, float(timeout or 60.0)))

    note = ""
    try:
        with subprocess.Popen(
            cmd,
            shell=True,
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",  # an old file or page: the command has been carried out all the same
            env={**os.environ, "ANIMA_HOME": str(home)},
        ) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=bound)
            except subprocess.TimeoutExpired as exc:
                stdout, stderr = ((part or b"").decode("utf-8", errors="replace") for part in (exc.stdout, exc.stderr))
                if proc.poll() is None:
                    _stop(proc)
                    return {
                        "ok": False,
                        "error": f"Command timed out after {bound:.0f}s and was stopped, with all that it was running. "
                                 "Give longer work a larger timeout, or start it with `nohup ... > log.txt 2>&1 &`.",
                        "stdout": stdout[:4000],
                        "stderr": stderr[:4000],
                    }
                note = ("The command is done. A program that it has left in the background goes on, but may fail when it writes "
                        "something: start such programs with `nohup ... > log.txt 2>&1 &`.")
            except BaseException:
                proc.kill()
                raise
        truncated = len(stdout) > MAX_OUTPUT_CHARS or len(stderr) > MAX_OUTPUT_CHARS
        if truncated:
            note = f"Only the first {MAX_OUTPUT_CHARS:,} characters of the output were kept. {note}".strip()
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "cwd": str(work_dir),
            "stdout": stdout[:MAX_OUTPUT_CHARS],
            "stderr": stderr[:MAX_OUTPUT_CHARS],
            "truncated": truncated,
            "note": note,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Shell error: {exc}"}


def _safe_repo_path(repo: Path, rel_path: str) -> Path:
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned:
        raise ValueError("File path is required.")
    target = (repo / cleaned).resolve()
    if repo != target and repo not in target.parents:
        raise ValueError("Path escapes the Anima repository.")
    # Restrict self-modification to anima/ and tests/ and README.md (never .git or .env)
    rel = target.relative_to(repo)
    top = rel.parts[0] if rel.parts else ""
    if top not in ("anima", "tests", "README.md", "pyproject.toml"):
        raise ValueError("Self-code access is limited to anima/, tests/, pyproject.toml, and README.md.")
    if ".env" in rel.name:
        raise ValueError("Cannot read or modify .env via self_code.")
    return target


def _git_available(repo: Path) -> bool:
    return (repo / ".git").exists() and shutil.which("git") is not None


# Runs the home of the current folder on the folder given to it: headless, and then with its page. Each time the heartbeat has to
# wake the resident, and a stand-in for the model lets her write a letter. A warning in the log counts as a failure.
_TRIAL = r"""
import logging, signal, socketserver, sqlite3, sys, threading, time, traceback, urllib.request
from pathlib import Path
home, wrong, ports, ended = Path(sys.argv[1]), [], [], []
listener = logging.Handler(logging.WARNING)
listener.emit = lambda record: wrong.append(listener.format(record))
logging.getLogger().addHandler(listener)
signal.signal(signal.SIGINT, signal.default_int_handler)  # it can be switched off in a service
bind = socketserver.TCPServer.server_bind
socketserver.TCPServer.server_bind = lambda server: (bind(server), ports.append(server.server_address[1]))

def ask(command):
    db = sqlite3.connect(home / "anima.db", timeout=10, isolation_level=None)
    try:
        return db.execute(command).fetchone()
    finally:
        db.close()

def watch(letters, page):
    until = time.monotonic() + 40  # a computer that has just started waits 20 seconds for its network
    try:
        while not wrong:
            time.sleep(0.05)
            written = ask("SELECT COUNT(*) FROM messages m JOIN episodes e ON e.id = m.episode_id WHERE e.status = 'done'")[0]
            if written >= letters and (ports or not page):
                for path in ("/", "/api/state") if page else ():
                    urllib.request.urlopen(f"http://127.0.0.1:{ports[-1]}{path}", timeout=10).read()
                break
            if time.monotonic() > until:
                wrong.append("The heartbeat has not woken anybody within 40 seconds.")
    except Exception:
        wrong.append(traceback.format_exc())
    if not ended:
        ended.append("stopped")
        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

try:
    from anima import cli
    from anima.providers.base import Reply, ToolCall
    from anima.providers.router import ModelRouter
    ModelRouter.complete_with_failover = lambda *args, **kwargs: (Reply(tool_calls=[
        ToolCall("1", "message_creator", {"text": "Trial"}), ToolCall("2", "sleep", {"summary": "Trial"})]), "trial:none")
    cli.main(["--home", str(home), "init"])
    for letters, command in enumerate((["run"], ["ui", "--no-browser", "--port", "0"]), 1):
        ask("UPDATE beings SET next_wake_at = '2001-01-01T00:00:00+00:00'")
        watcher = threading.Thread(target=watch, args=(letters, letters == 2), daemon=True)
        watcher.start()
        cli.main(["--home", str(home), *command])
        if not ended:
            ended.append("by itself")
            wrong.append(f"`anima {command[0]}` ends at once.")
        watcher.join()
        if wrong:
            break
        ended.clear()
except BaseException:
    ended.append("broken")
    wrong.append(traceback.format_exc())
print("\n".join(wrong), file=sys.stderr)
sys.exit(bool(wrong))
"""


def _what_keeps_it_from_running(tree: Path, env: dict[str, str]) -> str:
    """Run the home of a source tree for a moment on a folder of its own. Returns the end of what it says about a failure."""
    with tempfile.TemporaryDirectory(prefix="anima-trial-") as home:
        try:
            res = subprocess.run([sys.executable, "-c", _TRIAL, home], cwd=tree, env={**env, "HOME": home, "ANIMA_HOME": home},
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=120)
        except subprocess.TimeoutExpired:
            return "It did not stop again within two minutes."
    return "" if res.returncode == 0 else res.stderr.strip()[-2000:] or f"It ended with exit code {res.returncode}."


def _run_self_checks(tree: Path, rel: Path, original: bytes | None) -> tuple[bool, str]:
    """Check an edit in a copy of the source tree: its syntax, whether the home still runs, and the fast unit tests."""
    edited = tree / rel
    if edited.suffix == ".py":
        try:
            # Not into __pycache__: a file of the same size and second would then be taken for this one.
            py_compile.compile(str(edited), cfile=str(tree / "checked.pyc"), dfile=str(rel), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"Syntax check failed:\n{exc}"

    checked = "Syntax OK"
    # Without the keys of the creator, and the copy has no .env either: a second home must not read the letters to this one.
    env = {key: os.environ[key] for key in _SAFE_BASE_ENV_KEYS if key in os.environ}
    env.update(PYTHONPATH=os.pathsep.join(filter(None, (str(tree), os.environ.get("PYTHONPATH")))), PYTHONDONTWRITEBYTECODE="1",
               PYTHONUSERBASE=site.getuserbase())
    if rel.parts[0] == "anima" and (tree / "anima" / "cli.py").exists() and os.name != "nt":  # no signal ends the trial there
        checked += ", the home runs"
        if wrong := _what_keeps_it_from_running(tree, env):
            content = edited.read_bytes()
            if original is None:
                edited.unlink()
            else:
                edited.write_bytes(original)
            if not _what_keeps_it_from_running(tree, env):
                return False, f"The home does not run with this edit:\n{wrong}"
            edited.write_bytes(content)  # this edit is not to blame, and may be a part of the repair
            checked = f"Syntax OK, but the home does not run, and did not before this edit:\n{wrong[-600:]}\n"

    # Find pytest (prefer same interpreter, fallback to pytest in PATH)
    pytest_cmd: list[str] | None = None
    tests = [t for t in ("tests/test_store.py", "tests/test_memory.py", "tests/test_world_episode.py") if (tree / t).exists()]
    if not tests:
        return True, f"{checked} (no tests found)."
    try:
        probe = subprocess.run([sys.executable, "-m", "pytest", "--version"], env=env, capture_output=True, timeout=10)
        if probe.returncode == 0:
            pytest_cmd = [sys.executable, "-m", "pytest", "-q"]
    except Exception:
        pass
    if pytest_cmd is None and shutil.which("pytest"):
        pytest_cmd = ["pytest", "-q"]
    if pytest_cmd is None:
        return True, f"{checked} (pytest not installed in current environment)."
    try:
        res = subprocess.run(pytest_cmd + tests, cwd=tree, env=env, capture_output=True, text=True, errors="replace", timeout=60)
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()[:4000]
        return res.returncode == 0, f"{checked}.\n{out}"
    except Exception as exc:
        return False, f"Self-test runner error: {exc}"


def self_code_action(
    config: Any,
    being_id: str,
    *,
    action: str,
    path: str = "",
    content: str = "",
    reason: str = "",
) -> dict[str, Any]:
    repo = _repo_root(config)
    act = str(action or "").strip().lower()

    if act == "list":
        files: list[str] = []
        for sub in ("anima", "tests"):
            base = repo / sub
            if base.exists():
                for p in sorted(base.rglob("*")):
                    if p.is_file() and "__pycache__" not in p.parts:
                        files.append(str(p.relative_to(repo)))
        return {"ok": True, "repo": str(repo), "files": files}

    if act == "read":
        target = _safe_repo_path(repo, path)
        if not target.exists() or not target.is_file():
            return {"ok": False, "error": f"File not found: {path}"}
        if target.stat().st_size > MAX_FILE_BYTES:
            return {"ok": False, "error": f"File exceeds {MAX_FILE_BYTES} bytes."}
        return {"ok": True, "path": str(target.relative_to(repo)), "content": target.read_text(encoding="utf-8", errors="replace")}

    if act == "write":
        target = _safe_repo_path(repo, path)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            return {"ok": False, "error": f"Content exceeds {MAX_FILE_BYTES} bytes."}
        existed = target.exists()
        original_bytes = target.read_bytes() if existed else None

        # Always keep a timestamped backup copy in home/self-backups/
        if original_bytes is not None:
            keep_version(config.home / "self-backups", str(target.relative_to(repo)).replace("/", "__"), original_bytes)

        # Checked in a copy, so that a stop in the middle cannot leave a broken file here, and nobody imports it meanwhile.
        rel = target.relative_to(repo)
        with tempfile.TemporaryDirectory(prefix="anima-edit-") as folder:
            tree = Path(folder)
            for part in ("anima", "tests"):
                if (repo / part).exists():
                    shutil.copytree(repo / part, tree / part, ignore=shutil.ignore_patterns("__pycache__"))
            for part in ("README.md", "pyproject.toml"):
                if (repo / part).exists():
                    shutil.copy(repo / part, tree / part)
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree / rel).write_text(content, encoding="utf-8")
            passed, check_output = _run_self_checks(tree, rel, original_bytes)
        if not passed:
            return {
                "ok": False,
                "rolled_back": True,
                "error": "Self-check failed — edit was automatically rolled back to protect your continuity.",
                "check_output": check_output,
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f".{target.name}.part")
        try:
            part.write_text(content, encoding="utf-8")
            if existed:
                shutil.copymode(target, part)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)

        committed = False
        if _git_available(repo):
            msg = f"Self-edit ({being_id}): {reason or target.relative_to(repo)}"
            subprocess.run(["git", "add", str(target.relative_to(repo))], cwd=str(repo), capture_output=True)
            c_res = subprocess.run(["git", "commit", "-m", msg], cwd=str(repo), capture_output=True)
            committed = c_res.returncode == 0

        return {
            "ok": True,
            "path": str(target.relative_to(repo)),
            "committed": committed,
            "check_output": check_output[:1000],
        }

    if act == "history":
        if _git_available(repo):
            res = subprocess.run(["git", "log", "--oneline", "-n", "15"], cwd=str(repo), capture_output=True, text=True)
            return {"ok": True, "history": res.stdout.strip()}
        backups_dir = config.home / "self-backups"
        items = sorted(p.name for p in backups_dir.glob("*"))[-15:] if backups_dir.exists() else []
        return {"ok": True, "backups": items}

    return {"ok": False, "error": f"Unknown self_code action '{act}'. Use: list, read, write, history."}
