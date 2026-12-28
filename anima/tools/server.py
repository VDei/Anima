"""Server Mode tools: shell access and test-gated self-modification.

Enabled by default for dedicated servers / Mac mini deployments (`config.server_mode = True`),
and easily disabled on a personal workstation (`config.server_mode = False`).

Self-preservation ("do not harm yourself") is enforced mechanically:
- `run_shell` refuses commands that would delete the home SQLite database or its backups by accident.
- `self_code` checks every edit in a copy (`py_compile`, a trial start of the home, `pytest`)
  and keeps none that fails, so a being can never break her own waking.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import py_compile
import re
import shutil
import signal
import site
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

from ..core.being import keep_version
from ..credentials import without_credentials
from .mcp_client import _SAFE_BASE_ENV_KEYS

MAX_OUTPUT_CHARS = 16_000
MAX_FILE_BYTES = 256_000
_EDITING = threading.Lock()  # one edit after the other, so that each is checked together with those before it
_known: dict[tuple[str, str], str] = {}  # what a resident has last read or written of a file


def _repo_root(config: Any) -> Path:
    if getattr(config, "self_repo_path", ""):
        return Path(config.self_repo_path).expanduser().resolve()
    return Path(__file__).resolve().parent.parent.parent


_RM_RE = re.compile(r"\s*(?:(?:sudo|then|do|else|time|[{!])\s+)*rm\s")


def _each(word: re.Match[str]) -> str:
    """`dist/{css,js}` is two words for bash."""
    if "{" not in word[0] or "," not in word[0]:
        return word[0]
    ways = itertools.product(*(part[1:-1].split(",") if part[:1] == "{" and part[-1] == "}" and "," in part else [part] for part in re.split(r"(\{[^{}]*\})", word[0])))
    return " ".join("".join(way) for way in itertools.islice(ways, 100))


def _spelled_out(command: str, *, names: bool = False) -> str:
    """A command with whole paths in place of those like `../../backups`, which mean another folder after each `cd`. With `names` also in `rm backups`."""
    here, steps = "/", re.split(r"([;&|()\n]+)", command)
    for n, step in enumerate(steps):
        also = r"|(?!(?:sudo|then|do|else|time|rm)$)[\w.*]" if names and _RM_RE.match(step) else ""
        words = [os.path.normpath(os.path.join(here, word)) if re.match(rf"\.\.?$|[\w./][^/]*/|/{also}", word) else word  # `$f/x` may be anywhere
                 for word in re.split(r"([\s=<>]+)", step)]
        steps[n] = "".join(words)
        if went := re.match(r"\s*cd\s+([^\s-]\S*)", steps[n]):
            here = os.path.join(here, went[1])
    return "".join(steps)


def _looks_destructive_to_self(command: str, home: Path, work_dir: Path) -> str | None:
    """Keep her from deleting the home database or its backups by accident. It is no lock: a shell can reach everything."""
    user, place = os.path.realpath(os.path.expanduser("~")).lower(), str(home.resolve()).lower()

    def whole(name: Any) -> str:
        """A blank in the name of a folder, behind a backslash or in quotes, does not divide it."""
        return str(name).replace(" ", "\0")

    said = re.sub(r"\\ |(['\"])[^'\"\n]*\1", lambda part: whole(part[0]), command.replace("\\\n", " "))
    text = re.sub(r"[^\s;&|()]+", _each, re.sub(r"['\"\\]", "", f"cd {whole(work_dir)};{said}").lower())
    for name, path in (("${home}", user), ("$home", user), ("~/", f"{user}/"), ("${anima_home}", place), ("$anima_home", place)):
        text = text.replace(name, whole(path))
    text = re.sub(r"\bcd(?:[ \t]+~)?[ \t]*(?=[;&|)\n]|$)", f"cd {whole(user)}", text)
    removes = r"(?<![\w.-])(?:rm|rmdir|unlink|shred|truncate|-delete)(?!\S)"
    whole_home = r"\brm(?: -\S+)* (?:@home/*(?:\*|rooms/*)?|\*)(?:[ ;)]|$)"
    # The folder of the home, or one above it that takes it along, for example that of the program under `Application Support`.
    kept = {str(folder) for folder in (Path(place), *Path(place).parents)}
    for step in re.split(r"[;&|()\n]", _spelled_out(re.sub(r"(?<!\S)~(?![^\s;&|)])", whole(user), text), names=True)):
        if _RM_RE.match(step) and any((word.removesuffix("*").rstrip("/") or "/").replace("\0", " ") in kept for word in step.split()):
            return "Refused: Anima's memory database and backups lie in what this would delete ('do not harm yourself')."
    text = text.replace("\0", " ").replace(place, "/@home")
    # Also as it stands, because there are more ways to change a folder than can be followed here. And once with the real path, for one that
    # leads out of the home and in again. A blank in it would divide it, so otherwise it has a short name.
    for words in (text, _spelled_out(text), _spelled_out(text.replace("/@home", place))):
        words = re.sub(r"@home/+rooms/+\w[^\s;&|()]*", "room", words.replace(place, "@home").replace("/@home", "@home"))  # a room holds neither of them
        # The steps that remove something, and those that may say where. All others can read whatever they like.
        steps = ";".join(step for step in re.split(r"[;&\n]", words) if re.search(rf"\b(?:cd|for|while|done)\b|=|{removes}", step))
        removed = re.search(removes, steps) and ("anima.db" in steps or "@home" in steps and re.search(rf"backup|\*\.db|{whole_home}", steps))
        if removed or re.search(r">\s*(?:[^\s>]*anima\.db|@home/+backup)", words):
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
        listing = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, text=True, timeout=10, check=True).stdout
        parents = [tuple(map(int, line.split())) for line in listing.splitlines()]
    except (OSError, subprocess.SubprocessError, ValueError):
        # On macOS ps can be unavailable even for our own children. Request
        # only process and parent IDs for the current user, one row per cwd.
        if sys.platform != "darwin":
            return pids
        try:
            # A service can have a minimal PATH without /usr/sbin.
            listing = subprocess.run(["/usr/sbin/lsof", "-a", "-u", str(os.geteuid()), "-d", "cwd", "-F", "pR"],
                                     capture_output=True, text=True, timeout=3).stdout
            parents = [(int(child), int(parent)) for child, parent in re.findall(r"^p(\d+)\nR(\d+)$", listing, re.M)]
        except (OSError, subprocess.SubprocessError):
            return pids
    family = list(pids)
    for member in family:  # grows meanwhile
        family += [pid for pid, parent in parents if parent == member and pid not in family]
    return family


def _stop(proc: subprocess.Popen[bytes]) -> bool:
    """End a command that has used up its time, with all that it has started and that has not cut loose from it.

    A process group of its own would be easier to end, but would run on without a limit when the home is stopped.
    False if something is still there afterwards.
    """
    if os.name == "nt":
        proc.kill()
        return True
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
    return not family


def _read_beginning(pipe: Any, kept: bytearray, last: bytearray, over: threading.Event) -> None:
    """Read an output for as long as the command runs, so that it never has to wait, but keep only what she can get of it."""
    with pipe:
        while (part := pipe.read(65_536)) and not over.is_set():
            kept += part[:max(0, 4 * (MAX_OUTPUT_CHARS + 1) - len(kept))]  # a character has up to four bytes
            last += part
            del last[:-12_000]


def _read_end(pipe: Any, kept: bytearray) -> None:
    """The same for what counts at the end. An edit with an endless loop can print without end, too."""
    with pipe:
        while part := pipe.read(65_536):
            kept += part
            del kept[:-8000]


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

    # A relative folder is one of her room, which is called `room/` in every text that she reads.
    work_dir = (default_cwd / Path(re.sub(r"^room(/|$)", "", cwd.strip())).expanduser()).resolve()
    blocked = _looks_destructive_to_self(cmd, home, work_dir)
    if blocked:
        return {"ok": False, "error": blocked}

    work_dir.mkdir(parents=True, exist_ok=True)
    bound = max(5.0, min(300.0, float(timeout or 60.0)))

    note = ""
    over = threading.Event()
    try:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            executable=None if os.name == "nt" else shutil.which("bash"),  # models write for bash, and /bin/sh of Debian does some of it otherwise, without a word
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,  # not the terminal in which the home runs
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env={**os.environ, "ANIMA_HOME": str(home)},
        )
        until = time.monotonic() + bound
        outputs, ends = (bytearray(), bytearray()), (bytearray(), bytearray())
        readers = [threading.Thread(target=_read_beginning, args=(*pair, over), daemon=True) for pair in zip((proc.stdout, proc.stderr), outputs, ends)]
        try:
            for reader in readers:
                reader.start()
            for reader in readers:
                reader.join(max(0.0, until - time.monotonic()))
            proc.wait(max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        except BaseException:
            proc.kill()
            raise
        timed_out = proc.poll() is None
        stopped = timed_out and _stop(proc)
        # Odd bytes come from an old file or page: the command has been carried out all the same.
        stdout, stderr, *last = (bytes(kept).decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n") for kept in (*outputs, *ends))
        if timed_out:
            stdout, stderr = (text if len(text) <= 4000 else f"{text[:1000]}\n[... a part is left out here ...]\n{end[-3000:]}"  # where it hangs stands at the end
                              for text, end in zip((stdout, stderr), last))
            return {
                "ok": False,
                "error": f"Command timed out after {bound:.0f}s "
                         + ("and was stopped, with all that it was running. " if stopped else
                            "and could not be stopped: something of it still runs, maybe because of `sudo`. ")
                         + "Give longer work a larger timeout, or start it with `nohup ... > log.txt 2>&1 &`.",
                "stdout": stdout,
                "stderr": stderr,
            }
        if any(reader.is_alive() for reader in readers):
            note = ("The command is done. A program that it has left in the background goes on, but may fail when it writes "
                    "something: start such programs with `nohup ... > log.txt 2>&1 &`.")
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
    finally:
        over.set()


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
# wake the resident, and a stand-in for the model lets her write a letter. A warning in the log counts as a failure, but only an
# error ends the trial. Its exit code is 0, or says how far the home has come: one more for each step.
_TRIAL = r"""
import logging, signal, socketserver, sqlite3, sys, threading, time, traceback, urllib.request
from pathlib import Path
home, wrong, ports, ended, steps, over = Path(sys.argv[1]), [], [], [], [], threading.Event()
listener = logging.Handler(logging.WARNING)
listener.emit = lambda record: (len(wrong) < 50 and wrong.append(listener.format(record)), record.levelno > logging.WARNING and over.set())
logging.getLogger().addHandler(listener)
signal.signal(signal.SIGINT, signal.default_int_handler)  # it can be switched off in a service
bind = socketserver.TCPServer.server_bind
socketserver.TCPServer.server_bind = lambda server: (bind(server), ports.append(server.server_address[1]))
direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # a proxy in the settings of a Mac gets even these requests

def ask(command):
    db = sqlite3.connect(home / "anima.db", timeout=10, isolation_level=None)
    try:
        return db.execute(command).fetchone()
    finally:
        db.close()

def watch(letters, page):
    until = time.monotonic() + 40  # a computer that has just started waits 20 seconds for its network
    try:
        while not over.wait(0.05):
            written = ask("SELECT COUNT(*) FROM messages m JOIN episodes e ON e.id = m.episode_id WHERE e.status = 'done'")[0]
            if written >= letters and (ports or not page):
                steps.append("woken")
                for path in ("/", "/api/state") if page else ():
                    direct.open(f"http://127.0.0.1:{ports[-1]}{path}", timeout=10).read()
                    steps.append(path)
                break
            if time.monotonic() > until:
                wrong.append("The heartbeat has not woken anybody within 40 seconds.")
                break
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
    steps.append("init")
    for letters, command in enumerate((["run"], ["ui", "--no-browser", "--port", "0"]), 1):
        ask("UPDATE beings SET next_wake_at = '2001-01-01T00:00:00+00:00'")
        watcher = threading.Thread(target=watch, args=(letters, letters == 2), daemon=True)
        watcher.start()
        cli.main(["--home", str(home), *command])
        if ended:
            steps.append("stopped")
        else:
            ended.append("by itself")
            wrong.append(f"`anima {command[0]}` ends at once.")
        over.set()
        watcher.join()
        if "woken" not in steps:
            break
        ended.clear()
        over.clear()
    logging.getLogger().removeHandler(listener)
    from anima.config import Config
    Config.load(home / "saved")  # an edit must understand the settings of this home. Last, as they can be damaged themselves
except BaseException:
    ended.append("broken")
    wrong.append(traceback.format_exc())
print("\n".join(wrong), file=sys.stderr)
sys.exit(1 + len(steps) if wrong else 0)
"""


def _copy_tables(db: Path, trial: Path) -> None:
    """Give a trial the tables of this home, without a row. A new home gets every new column, but this one only by a migration."""
    try:
        with closing(sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)) as old, closing(sqlite3.connect(trial)) as new:
            made = old.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid").fetchall()
            virtual = tuple(f"{name}_" for name, sql in made if sql.upper().startswith("CREATE VIRTUAL"))  # brings its own along
            new.executescript(";\n".join(["BEGIN", *(sql for name, sql in made if not name.startswith(virtual)), "COMMIT;"]))
    except sqlite3.Error:  # there is none yet, or it is damaged: then the trial begins with a new home
        pass


def _what_keeps_it_from_running(tree: Path, env: dict[str, str], db: Path) -> tuple[int, str]:
    """Run the home of a source tree for a moment on a folder of its own. Returns how far it has come, and what it says about a failure."""
    with tempfile.TemporaryDirectory(prefix="anima-trial-") as home:
        _copy_tables(db, Path(home) / "anima.db")
        (Path(home) / "saved").mkdir()
        with contextlib.suppress(OSError, ValueError):
            config = db.with_name("config.json")
            public = without_credentials(config, json.loads(config.read_text(encoding="utf-8")))
            (Path(home) / "saved" / "config.json").write_text(json.dumps(public), encoding="utf-8")
        said = bytearray()
        trial = subprocess.Popen([sys.executable, "-c", _TRIAL, home], cwd=tree, env={**env, "HOME": home, "ANIMA_HOME": home},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=0)
        reader = threading.Thread(target=_read_end, args=(trial.stderr, said), daemon=True)
        reader.start()
        try:
            trial.wait(120)
        except subprocess.TimeoutExpired:
            return 0, "It did not stop again within two minutes."
        finally:
            trial.kill()
            trial.wait()
            reader.join(5.0)
    if trial.returncode == 0:
        return 99, ""  # further than any that fails
    return max(0, trial.returncode), said.decode("utf-8", errors="replace").strip()[-2000:] or f"It ended with exit code {trial.returncode}."


def _run_self_checks(tree: Path, rel: Path, original: bytes | None, db: Path) -> tuple[bool, str]:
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
        reached, wrong = _what_keeps_it_from_running(tree, env, db)
        if wrong:
            content = edited.read_bytes()
            if original is None:
                edited.unlink()
            else:
                edited.write_bytes(original)
            if _what_keeps_it_from_running(tree, env, db)[0] > reached:  # without the edit it comes further
                return False, f"The home does not run with this edit (tried with empty copies of its tables):\n{wrong}"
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


def self_code_action(config: Any, being_id: str, *, action: str, path: str = "", content: str = "", reason: str = "") -> dict[str, Any]:
    act = str(action or "").strip().lower()
    with _EDITING if act == "write" else nullcontext():
        return _self_code(config, being_id, act, path, content, reason)


def _self_code(config: Any, being_id: str, act: str, path: str, content: str, reason: str) -> dict[str, Any]:
    repo = _repo_root(config)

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
        raw = target.read_bytes()
        _known[being_id, str(target)] = hashlib.sha256(raw).hexdigest()
        return {"ok": True, "path": str(target.relative_to(repo)), "content": raw.decode("utf-8", errors="replace")}

    if act == "write":
        target = _safe_repo_path(repo, path)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            return {"ok": False, "error": f"Content exceeds {MAX_FILE_BYTES} bytes."}
        existed = target.exists()
        original_bytes = target.read_bytes() if existed else None
        if existed and (known := _known.get((being_id, str(target)))) != hashlib.sha256(original_bytes).hexdigest():
            return {"ok": False, "error": "Not saved: " + ("somebody else has changed this file since you read it. Read it again first." if known else
                                                           "this would replace the whole file, and you have not read it since the home has started. Read it first.")}

        # Always keep a timestamped backup copy in home/self-backups/
        if original_bytes is not None:
            keep_version(config.home / "self-backups", str(target.relative_to(repo)).replace("/", "__"), original_bytes)

        # Checked in a copy, so that a stop in the middle cannot leave a broken file here, and nobody imports it meanwhile.
        rel = target.relative_to(repo)
        with tempfile.TemporaryDirectory(prefix="anima-edit-") as folder:
            tree = Path(folder)
            for part in ("anima", "tests"):
                if (repo / part).exists():
                    shutil.copytree(repo / part, tree / part, ignore=lambda where, names: [  # Emacs marks an open file with a link to nowhere
                        name for name in names if name == "__pycache__" or not os.path.exists(os.path.join(where, name))])
            for part in ("README.md", "pyproject.toml"):
                if (repo / part).exists():
                    shutil.copy(repo / part, tree / part)
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree / rel).write_text(content, encoding="utf-8")
            passed, check_output = _run_self_checks(tree, rel, original_bytes, config.db_path)
        if not passed:
            return {
                "ok": False,
                "rolled_back": True,
                "error": "Self-check failed — edit was automatically rolled back to protect your continuity.",
                "check_output": check_output,
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f".{target.name}.part")
        if (target.read_bytes() if target.exists() else None) != original_bytes:  # by `git pull`
            return {"ok": False, "error": "Not saved: somebody else has changed this file while your edit was being checked. Read it again first."}
        config.refresh()
        if not config.server_mode:
            return {"ok": False, "error": "Not saved: your creator has switched off Server Mode while your edit was being checked."}
        try:
            part.write_text(content, encoding="utf-8")
            if existed:
                shutil.copymode(target, part)
            os.replace(part, target)
            _known[being_id, str(target)] = hashlib.sha256(target.read_bytes()).hexdigest()
        finally:
            part.unlink(missing_ok=True)

        committed = False
        if _git_available(repo):
            msg = f"Self-edit ({being_id}): {reason or rel}"
            subprocess.run(["git", "add", str(rel)], cwd=repo, stdin=subprocess.DEVNULL, capture_output=True)
            # Not signed: a signature would say that the owner of the key has written this, and can wait for their passphrase.
            c_res = subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-m", msg, "--", str(rel)],
                                   cwd=repo, stdin=subprocess.DEVNULL, capture_output=True)
            committed = c_res.returncode == 0

        return {
            "ok": True,
            "path": str(target.relative_to(repo)),
            "committed": committed,
            "check_output": check_output[:1000],
            "note": "Saved. The home that runs now goes on with the old code until its next restart. Say so to your creator if they wait for this change.",
        }

    if act == "history":
        if _git_available(repo):
            res = subprocess.run(["git", "log", "--oneline", "-n", "15"], cwd=str(repo), capture_output=True, text=True)
            return {"ok": True, "history": res.stdout.strip()}
        backups_dir = config.home / "self-backups"
        items = sorted(p.name for p in backups_dir.glob("*"))[-15:] if backups_dir.exists() else []
        return {"ok": True, "backups": items}

    return {"ok": False, "error": f"Unknown self_code action '{act}'. Use: list, read, write, history."}
