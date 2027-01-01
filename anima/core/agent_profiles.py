"""Per-home CLI installations and accounts shared by Settings and the task keeper."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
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
_MAC = sys.platform == "darwin"


class KeychainUnavailable(ValueError):
    """Keep the current account when macOS cannot provide the requested storage."""


class FileFallback(KeychainUnavailable):
    """A managed session has a credentials file and needs to be reconnected."""


def shared_login(name: str) -> bool:
    return _MAC and name == "agy"


def new_session(name: str, folder: Path) -> dict:
    info = {"profile": folder.name}
    if _MAC and name in NATIVE:
        info["mac_keychain"] = True
    return info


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
    if "mac_keychain" in info and (info["mac_keychain"] is not True or name not in NATIVE
                                   or info["mode"] not in ("native", "terminal")):
        raise ValueError("Invalid Keychain profile")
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


def signed_out(folder: Path, info: dict) -> bool:
    if info["mode"] == "off":
        return True
    if not info.get("profile"):
        return False
    profile = folder / info["profile"]
    return profile.is_symlink() or not profile.is_dir() or (profile / ".signed-out").exists()


def _retired(folder: Path, info: dict) -> list[str]:
    return [entry for entry in info.get("retired", []) if isinstance(entry, str)
            and re.fullmatch(r"profile-[0-9a-f]{32}", entry) and entry != info.get("profile")
            and os.path.lexists(folder / entry)]


def describe(home: Path, name: str) -> dict:
    try:
        info = account(home, name)
        folder = root(home, name)
        private = os.path.lexists(folder / "runtime")
        return {"installed": bool(program(home, name)), "private": private, "mode": info["mode"],
                "shared_login": shared_login(name), "mac_keychain": bool(info.get("mac_keychain")),
                "checked": False if signed_out(folder, info) else None,
                "cleanup": bool(_retired(folder, info)),
                "package": PACKAGES[name], "provider": info.get("provider"), "model": info.get("model"),
                "supported": os.name != "nt"}
    except (OSError, ValueError, TypeError):
        return {"installed": False, "mode": "error", "supported": False}


def setup_proxies() -> dict[str, str]:
    env = {}
    # Device login and status can need the same proxy as the installer. Only
    # plain proxy origins are safe here, never userinfo, paths or query strings.
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(key, "")
        if re.fullmatch(r"https?://(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?/?", value):
            env[key] = value
    if env:
        for key in ("NO_PROXY", "no_proxy"):
            value = os.environ.get(key, "")
            if re.fullmatch(r"[a-zA-Z0-9.,:*_ /\[\]-]+", value):
                env[key] = value
    return env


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
        if (folder / ".claude").is_symlink():
            raise ValueError("Invalid Claude directory")
        env.update(CLAUDE_CONFIG_DIR=str(folder / ".claude"), DISABLE_AUTOUPDATER="1", DISABLE_UPDATES="1")
    if name == "codex":
        codex_home = folder / ".codex"
        if codex_home.is_symlink():
            raise ValueError("Invalid Codex directory")
        codex_home.mkdir(mode=0o700, exist_ok=True)
        env["CODEX_HOME"] = str(codex_home)
    return env


def _check_keychain(env: dict[str, str]) -> None:
    # Query the default under the exact HOME used by the CLI. Never create,
    # unlock, reset or change the search list of the user's keychains.
    try:
        probe = subprocess.run(["/usr/bin/security", "default-keychain"], env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=5)
        path = Path(os.fsdecode(probe.stdout).strip().strip('"'))
        if not probe.returncode and path.is_absolute() and path.is_file():
            return
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    raise KeychainUnavailable("Check the default macOS login keychain and try again.")


def check_storage(name: str, folder: Path, info: dict, *, after_run: bool = False) -> None:
    # Some CLI versions silently switch to files when the keychain is locked.
    fallback = {"claude": ".claude/.credentials.json", "codex": ".codex/auth.json"}.get(name)
    if not info.get("mac_keychain") or not fallback or not os.path.lexists(folder / fallback):
        return
    if after_run:
        # Only a new file under the private profile, never a host or legacy file.
        directory, filename = fallback.split("/")
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            with ExitStack() as stack:
                parent = os.open(folder, flags)
                stack.callback(os.close, parent)
                fd = os.open(directory, flags, dir_fd=parent)
                stack.callback(os.close, fd)
                os.unlink(filename, dir_fd=fd)
        except OSError:
            pass
        else:
            raise KeychainUnavailable("The CLI could not save its session in Keychain.")
    raise FileFallback("Reconnect the CLI to use Keychain storage.")


@contextmanager
def watch_storage(name: str, folder: Path, info: dict) -> Iterator[None]:
    check_storage(name, folder, info)
    try:
        yield
    finally:
        check_storage(name, folder, info, after_run=True)


def session_env(name: str, folder: Path, info: dict) -> dict[str, str]:
    """New Mac sessions opt in at login. Installers and old profiles keep their private HOME."""
    env = profile_env(name, folder)
    if info.get("mac_keychain"):
        if not _MAC or name not in NATIVE or not os.path.isabs(os.environ.get("HOME", "")):
            raise KeychainUnavailable("Reconnect this account on this computer.")
        env["HOME"] = os.environ["HOME"]
        env.update(setup_proxies())
        check_storage(name, folder, info)
        _check_keychain(env)
    if name == "agy":
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def cli_args(name: str, info: dict, args: tuple[str, ...]) -> tuple[str, ...]:
    # Explicit on exec as well: the restricted task ignores the user's config.toml.
    if name == "codex" and info.get("mac_keychain"):
        return ("-c", 'cli_auth_credentials_store="keyring"', *args)
    return args


def native_status(name: str, code: int, output: str) -> str:
    if code == 0:
        return "verified"
    if code != 1:
        return "unavailable"
    # agy returns 1 for both a missing login and a failed online verification.
    if name == "agy" and not re.search(r"(?i)\bnot (?:signed|logged) in\b", output):
        return "unavailable"
    return "signed_out"


def managed_env(home: Path, name: str) -> dict[str, str] | None:
    """Resolve in the parent. Neither the keeper nor the CLI needs the vault key."""
    info = account(home, name, unlock=True)
    if info["mode"] == "host":
        return None
    if signed_out(root(home, name), info):
        raise ValueError("Sign in to this agent in Settings first.")
    env = session_env(name, root(home, name) / info["profile"], info)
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


class AccountChanged(Exception):
    pass


def revision(info: dict) -> str:
    return info.get("revision") or info.get("profile") or info["mode"]


class ActiveTask(Exception):
    pass


class SessionBusy(Exception):
    pass


@contextmanager
def session_guard(home: Path, name: str, *, shared: bool = False) -> Iterator[None]:
    """Reserve shared Mac sign-in across the web server and terminal.

    Task admission holds a reader lock until the queued row commits. After that
    require_idle protects the running task without keeping a lock in the CLI.
    """
    if not shared_login(name):
        yield
        return
    import fcntl
    path = root(home, name, create=True) / ".session.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SessionBusy() from None
        yield
    finally:
        os.close(fd)


def require_idle(c: Any, name: str) -> None:
    # Cancellation changes the status before the keeper stops and releases its profile.
    if c.execute("SELECT 1 FROM background_tasks t WHERE t.mode='cli' AND t.model=? "
                 "AND (t.status IN ('queued','running') OR EXISTS "
                 "(SELECT 1 FROM kv WHERE key='cli_agent:' || t.id)) LIMIT 1", (name,)).fetchone():
        raise ActiveTask()


class CleanupPending(Exception):
    """The selected profile is committed. A previous profile still needs cleanup."""


def cleanup(store: Any, home: Path, name: str) -> None:
    folder = root(home, name)
    with store.tx():
        for retired in _retired(folder, account(home, name)):
            path = folder / retired
            try:
                if path.is_symlink() or not path.is_dir():
                    path.unlink(missing_ok=True)
                else:
                    shutil.rmtree(path)
            except OSError:
                raise CleanupPending() from None


def publish(store: Any, home: Path, name: str, info: dict, *, expected: str | None = None) -> None:
    """Use the task admission lock so a running CLI never loses its profile."""
    folder = root(home, name, create=True)
    with store.tx() as c:
        require_idle(c, name)
        old = account(home, name)
        if expected is not None and revision(old) != expected:
            raise AccountChanged()
        info = {**info, "revision": uuid.uuid4().hex}
        retired = _retired(folder, old)
        if old.get("profile") and old["profile"] != info.get("profile"):
            retired.append(old["profile"])
        # Commit the cleanup list with the account switch so a retry survives a restart.
        credentials.write_document(folder / ACCOUNT, {**info, "retired": retired} if retired else info)
    if retired:
        cleanup(store, home, name)


def interactive_only(help_text: str) -> bool:
    return "Available subcommands:" in help_text and not re.search(r"(?m)^\s+login\s+", help_text)


def terminal_login(config: Any, name: str, *, check_home: Callable[[], None]) -> int:
    """For vendor versions that require an interactive TTY or provider chooser."""
    from ..store import Store

    check_home()
    try:
        with session_guard(config.home, name):
            if shared_login(name):
                with closing(Store(config.db_path)) as store, store.tx() as c:
                    require_idle(c, name)
            return _terminal_login(config, name, check_home=check_home)
    except SessionBusy:
        raise SystemExit("Another setup is already in progress for this agent.") from None
    except ActiveTask:
        raise SystemExit("Wait for the current agent task to finish.") from None


def _terminal_login(config: Any, name: str, *, check_home: Callable[[], None]) -> int:
    from ..store import Store

    expected = revision(account(config.home, name))
    exe = program(config.home, name)
    if not exe:
        raise SystemExit("Install this CLI in Settings first.")
    if shared_login(name):
        print("Antigravity uses the Mac user's session. Signing in affects other apps and homes. "
              "Disconnecting from Anima will not sign out the Mac.")
        if input("Connect this Mac account? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    folder = root(config.home, name, create=True) / ("profile-" + uuid.uuid4().hex)
    folder.mkdir(mode=0o700)
    try:
        info = new_session(name, folder)
        env = session_env(name, folder, info)
        native = NATIVE.get(name)
        if name == "agy":
            help_text = subprocess.run([exe, "--help"], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12, umask=0o077).stdout
            if interactive_only(help_text.decode(errors="replace")):
                native = None

        def status() -> str:
            assert native
            result = subprocess.run([exe, *cli_args(name, info, native[1])], cwd=folder, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=20, umask=0o077)
            return native_status(name, result.returncode, result.stdout.decode(errors="replace"))

        current = status() if native and shared_login(name) else "signed_out"
        if current == "unavailable":
            print("Could not verify the Mac session. Check connectivity and Keychain access.")
            return 1
        if current != "verified":
            args = native[0] if native else ("auth", "login") if name == "opencode" else ()
            if not args:
                print("Complete the sign-in in the CLI, then exit it. In Qwen Code use /auth.")
            if subprocess.run([exe, *cli_args(name, info, args)], cwd=folder, env=env, umask=0o077).returncode:
                return 1
            check_storage(name, folder, info, after_run=True)
            if native and status() != "verified":
                print("Sign-in was not confirmed. Kept the previous profile.")
                return 1
        check_storage(name, folder, info, after_run=True)
        if input("Use this signed-in profile for this home? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
        check_home()  # The database may have changed during interactive sign-in.
        store = Store(config.db_path)
        try:
            publish(store, config.home, name, {"mode": "terminal", **info}, expected=expected)
        except AccountChanged:
            raise SystemExit("Another sign-in finished first. Kept the newer profile.") from None
        except CleanupPending:
            raise SystemExit("Profile saved. Retry removal of the previous profile in Settings.") from None
        finally:
            store.close()
        print("Profile saved. Delegation permissions are unchanged.")
        return 0
    except KeychainUnavailable as exc:
        print(str(exc))
        return 1
    except subprocess.TimeoutExpired:
        print("The CLI did not respond. Kept the previous profile.")
        return 1
    finally:
        if account(config.home, name).get("profile") != folder.name:
            shutil.rmtree(folder, ignore_errors=True)
