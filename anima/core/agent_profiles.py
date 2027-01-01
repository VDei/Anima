"""Per-home CLI installations and accounts shared by Settings and the task keeper."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import credentials
from ..tools.mcp_client import _SAFE_BASE_ENV_KEYS

PACKAGES = {
    "claude": "@anthropic-ai/claude-code", "codex": "@openai/codex",
    "qwen": "@qwen-code/qwen-code", "opencode": "opencode-ai",
    "agy": "https://antigravity.google/cli/install.sh",
}
KEYS = {
    "qwen": {"dashscope": "OPENAI_API_KEY", "openai": "OPENAI_API_KEY"},
    "opencode": {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "opencode-go": "OPENCODE_API_KEY"},
}
NATIVE = {
    "claude": (("auth", "login"), ("auth", "status")),
    "codex": (("login", "--device-auth"), ("login", "status")),
    "agy": (("login", "--no-browser"), ("login", "--status")),
}
ACCOUNT = "agent-account.json"


def root(home: Path, name: str, *, create: bool = False) -> Path:
    if name not in PACKAGES:
        raise ValueError("Unknown agent")
    folder = home / "agent-clis"
    for path in (folder, folder / name):
        if path.is_symlink():
            raise ValueError("Invalid agent directory")
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
            path.chmod(0o700)
    return folder / name


def binary(runtime: Path, name: str) -> Path:
    return runtime / ".local/bin/agy" if name == "agy" else runtime / "node_modules/.bin" / name


def program(home: Path, name: str) -> str:
    runtime = root(home, name) / "runtime"
    if not os.path.lexists(runtime):
        return shutil.which(name) or ""
    path = binary(runtime, name)
    # A missing private install must never silently select a different executable on PATH.
    if runtime.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(runtime.resolve()):
        return ""
    return str(path) if os.access(path, os.X_OK) else ""


def account(home: Path, name: str, *, unlock: bool = False) -> dict:
    path = root(home, name) / ACCOUNT
    if path.is_symlink():
        raise ValueError("Invalid agent account")
    if not path.exists():
        return {"mode": "host"}
    info = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(info, dict) or info.get("mode") not in ("native", "key", "terminal", "off", "host"):
        raise ValueError("Invalid agent account")
    if info["mode"] in ("off", "host") and "profile" in info:
        raise ValueError("Unexpected profile")
    if info["mode"] in ("native", "key", "terminal"):
        if not re.fullmatch(r"profile-[0-9a-f]{32}", str(info.get("profile"))):
            raise ValueError("Invalid profile")
        if info["mode"] == "key":
            if info.get("provider") not in KEYS.get(name, {}) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,120}", str(info.get("model", ""))):
                raise ValueError("Invalid provider")
            if unlock:
                info = credentials.unseal(path, info)
                if not isinstance(info.get("key"), str) or not info["key"]:
                    raise ValueError("Missing key")
        elif info["mode"] == "native" and name not in NATIVE:
            raise ValueError("Invalid sign-in")
    if not unlock:
        info.pop("key", None)
    return info


def describe(home: Path, name: str) -> dict:
    try:
        info = account(home, name)
        folder = root(home, name)
        private = os.path.lexists(folder / "runtime")
        profile = folder / info["profile"] if "profile" in info else None
        signed_out = profile and (profile.is_symlink() or not profile.is_dir() or (profile / ".signed-out").exists())
        return {"installed": bool(program(home, name)), "private": private, "mode": info["mode"],
                "checked": False if signed_out else None,
                "package": PACKAGES[name], "provider": info.get("provider"), "model": info.get("model"),
                "supported": os.name != "nt"}
    except (OSError, ValueError, TypeError):
        return {"installed": False, "mode": "error", "supported": False}


def host_env(config: Any) -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_BASE_ENV_KEYS if key in os.environ}
    for name in map(str, config.cli_agents_env):
        if name in {"ANIMA_AGENT_KEY_NAME", "ANIMA_AGENT_MODEL"}:
            continue
        if value := config._lookup_env_or_dotenv(name):
            env[name] = value
    return {**env, "TERM": "dumb", "NO_COLOR": "1"}


def clean_env() -> dict[str, str]:
    return {**{k: os.environ[k] for k in _SAFE_BASE_ENV_KEYS if k in os.environ},
            "NO_COLOR": "1", "TERM": "dumb"}


def profile_env(name: str, folder: Path) -> dict[str, str]:
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Missing or invalid agent profile")
    # Stop upward .env discovery before the CLI can reach the home settings.
    if not os.path.lexists(folder / ".env"):
        (folder / ".env").touch(mode=0o600, exist_ok=True)
    env = {**clean_env(), "HOME": str(folder), "XDG_DATA_HOME": str(folder / ".local/share"),
           "XDG_CONFIG_HOME": str(folder / ".config"), "XDG_CACHE_HOME": str(folder / ".cache"),
           "XDG_STATE_HOME": str(folder / ".local/state")}
    if name == "claude":
        env.update(CLAUDE_CONFIG_DIR=str(folder / ".claude"), DISABLE_AUTOUPDATER="1", DISABLE_UPDATES="1")
    if name == "codex":
        codex_home = folder / ".codex"
        if codex_home.is_symlink():
            raise ValueError("Invalid Codex directory")
        codex_home.mkdir(mode=0o700, exist_ok=True)
        env["CODEX_HOME"] = str(codex_home)
    return env


def managed_env(home: Path, name: str) -> dict[str, str] | None:
    """Resolve in the parent. Neither the keeper nor the CLI needs the vault key."""
    info = account(home, name, unlock=True)
    if info["mode"] == "host":
        return None
    if info["mode"] == "off":
        raise ValueError("Sign in to this agent in Settings first.")
    env = profile_env(name, root(home, name) / info["profile"])
    if info["mode"] == "key":
        provider = info["provider"]
        var = KEYS[name][provider]
        env[var] = info["key"]
        env["ANIMA_AGENT_KEY_NAME"] = var
        if name == "qwen":
            env["OPENAI_MODEL"] = info["model"]
            env["OPENAI_BASE_URL"] = ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1" if provider == "dashscope"
                                      else "https://api.openai.com/v1")
        else:
            env["ANIMA_AGENT_MODEL"] = provider + "/" + info["model"]
    return env


class ActiveTask(Exception):
    pass


def require_idle(c: Any, name: str) -> None:
    # Cancellation changes the status before the keeper stops and releases its profile.
    if c.execute("SELECT 1 FROM background_tasks t WHERE t.mode='cli' AND t.model=? "
                 "AND (t.status IN ('queued','running') OR EXISTS "
                 "(SELECT 1 FROM kv WHERE key='cli_agent:' || t.id)) LIMIT 1", (name,)).fetchone():
        raise ActiveTask()


def publish(store: Any, home: Path, name: str, info: dict) -> None:
    """Use the task admission lock so a running CLI never loses its profile."""
    folder = root(home, name, create=True)
    with store.tx() as c:
        require_idle(c, name)
        old = account(home, name)
        credentials.write_document(folder / ACCOUNT, info)
    retired = old.get("profile")
    if retired and retired != info.get("profile") and re.fullmatch(r"profile-[0-9a-f]{32}", retired):
        path = folder / retired
        if not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)


def terminal_login(config: Any, name: str, *, check_home: Callable[[], None]) -> int:
    """For vendor versions that require an interactive TTY or provider chooser."""
    from ..store import Store

    check_home()
    exe = program(config.home, name)
    if not exe:
        raise SystemExit("Install this CLI in Settings first.")
    folder = root(config.home, name, create=True) / ("profile-" + uuid.uuid4().hex)
    folder.mkdir(mode=0o700)
    try:
        args = {"claude": ["auth", "login"], "codex": ["login", "--device-auth"],
                "agy": [], "opencode": ["auth", "login"], "qwen": []}[name]
        if not args:
            print("Complete the sign-in in the CLI, then exit it. In Qwen Code use /auth.")
        if subprocess.run([exe, *args], cwd=folder, env=profile_env(name, folder), umask=0o077).returncode:
            return 1
        if input("Use this signed-in profile for this home? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
        check_home()  # The database may have changed during interactive sign-in.
        store = Store(config.db_path)
        try:
            publish(store, config.home, name, {"mode": "terminal", "profile": folder.name})
        except ActiveTask:
            raise SystemExit("Wait for the current agent task to finish.") from None
        finally:
            store.close()
        print("Profile saved. Delegation permissions are unchanged.")
        return 0
    finally:
        if account(config.home, name).get("profile") != folder.name:
            shutil.rmtree(folder, ignore_errors=True)
