"""Server Mode tools: shell access and test-gated self-modification.

Enabled by default for dedicated servers / Mac mini deployments (`config.server_mode = True`),
and easily disabled on a personal workstation (`config.server_mode = False`).

Self-preservation ("do not harm yourself") is enforced mechanically:
- `run_shell` refuses commands targeting the home SQLite database or backups directory.
- `self_code` validates every edit with `py_compile` + `pytest` and automatically rolls
  back any change that breaks syntax or tests, so a being can never break her own waking.
"""

from __future__ import annotations

import os
import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..store import utc_now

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

    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=bound,
            env={**os.environ, "ANIMA_HOME": str(home)},
        )
        stdout = (proc.stdout or "")[:MAX_OUTPUT_CHARS]
        stderr = (proc.stderr or "")[:MAX_OUTPUT_CHARS]
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "cwd": str(work_dir),
            "stdout": stdout,
            "stderr": stderr,
            "truncated": len(proc.stdout or "") > MAX_OUTPUT_CHARS or len(proc.stderr or "") > MAX_OUTPUT_CHARS,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": f"Command timed out after {bound:.0f}s.",
            "stdout": (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))[:4000],
            "stderr": (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))[:4000],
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


def _run_self_checks(repo: Path, target: Path) -> tuple[bool, str]:
    """Verify syntax of edited Python files and run fast unit tests."""
    if target.suffix == ".py":
        try:
            py_compile.compile(str(target), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"Syntax check failed:\n{exc}"

    tests_dir = repo / "tests"
    if not tests_dir.exists():
        return True, "Syntax OK (no tests/ directory present)."

    # Find pytest (prefer same interpreter, fallback to pytest in PATH)
    pytest_cmd: list[str] | None = None
    try:
        probe = subprocess.run([sys.executable, "-m", "pytest", "--version"], capture_output=True, timeout=10)
        if probe.returncode == 0:
            pytest_cmd = [sys.executable, "-m", "pytest", "-q", "tests/test_store.py", "tests/test_memory.py", "tests/test_world_episode.py"]
    except Exception:
        pass
    if pytest_cmd is None and shutil.which("pytest"):
        pytest_cmd = ["pytest", "-q", "tests/test_store.py", "tests/test_memory.py", "tests/test_world_episode.py"]
    if pytest_cmd is None:
        return True, "Syntax OK (pytest not installed in current environment)."

    # Keep only existing core test files
    existing_tests = [t for t in pytest_cmd[3:] if (repo / t).exists()]
    if not existing_tests:
        return True, "Syntax OK."
    cmd = pytest_cmd[:3] + existing_tests
    try:
        res = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=60)
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()[:4000]
        return res.returncode == 0, out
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
        backups_dir = config.home / "self-backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = utc_now().replace(":", "").replace("-", "")
        if original_bytes is not None:
            safe_name = str(target.relative_to(repo)).replace("/", "__")
            (backups_dir / f"{stamp}_{safe_name}").write_bytes(original_bytes)

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        passed, check_output = _run_self_checks(repo, target)
        if not passed:
            # Automatic rollback: protect the being from breaking herself
            if existed and original_bytes is not None:
                target.write_bytes(original_bytes)
            elif not existed and target.exists():
                target.unlink()
            return {
                "ok": False,
                "rolled_back": True,
                "error": "Self-check failed — edit was automatically rolled back to protect your continuity.",
                "check_output": check_output,
            }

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
