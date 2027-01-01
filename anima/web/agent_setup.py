"""Fixed, creator-initiated installation and sign-in operations. No terminal output crosses the API."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import credentials
from ..core import agent_profiles as profiles
from ..tools.web import _http_opener
from .connections import _check_key

_HOSTS = {
    "claude": {"claude.ai", "platform.claude.com", "console.anthropic.com", "claude.com"},
    "codex": {"auth.openai.com", "chatgpt.com"},
    "agy": {"accounts.google.com", "antigravity.google", "antigravity.google.com"},
}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DEVICE_CODE = re.compile(r"(?m)^\s*([A-Z0-9]{3,6}-[A-Z0-9]{3,6})\s*$")


class SetupError(Exception):
    """Only our own stable reason codes may reach the browser."""


def _prompt(name: str, output: str) -> dict[str, str]:
    text = _ANSI.sub("", output)
    for match in re.finditer(r'''https://[^\s<>"'\x00-\x1f]+(?=\s|$)''', text):
        url = match.group().rstrip(".,")
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        if parts.netloc not in _HOSTS[name] or len(url) > 8192 or "\\" in url:
            continue
        if name == "codex":
            code = _DEVICE_CODE.search(text)
            if code and parts.path.rstrip("/") in ("/codex/device", "/device"):
                return {"url": url, "device": code[1]}
        elif ("oauth" in parts.path.lower() or "authorize" in parts.path.lower() or "auth" in parts.path.lower()):
            return {"url": url}
    return {}


@dataclass
class Job:
    name: str
    action: str
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    result: str = ""
    expected: str | None = None
    prompt: dict = field(default_factory=dict)
    code: str = ""
    cancelled: bool = False
    submitted: bool = False
    thread: threading.Thread | None = None

    def guard(self) -> None:
        if self.cancelled:
            raise SetupError("cancelled")


def _run(job: Job, args: list[str], cwd: Path, env: dict, timeout: int, *, login: bool = False) -> tuple[int, str]:
    """Drain both pipes with a bounded in-memory tail. Stop the process group on cancel/timeout."""
    job.guard()
    until = time.monotonic() + timeout
    with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE if login else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                          bufsize=0, umask=0o077) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        tail = b""
        try:
            while selector.get_map() or proc.poll() is None:
                job.guard()
                if time.monotonic() >= until:
                    raise SetupError("expired")
                if login and job.code:
                    proc.stdin.write((job.code + "\n").encode())
                    job.code = ""
                    proc.stdin.close()
                if selector.select(0.15):
                    data = os.read(proc.stdout.fileno(), 16384)
                    if not data:
                        selector.unregister(proc.stdout)
                        continue
                    tail = (tail + data)[-65536:]
                    if login and not job.submitted:
                        prompt = _prompt(job.name, tail.decode(errors="replace"))
                        if prompt:
                            job.prompt = prompt
            return proc.returncode, tail.decode(errors="replace")
        finally:
            if proc.poll() is None or selector.get_map():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def _install(job: Job, root: Path, store: Any) -> None:
    name = job.name
    target = root / "runtime"
    if job.action == "install" and os.path.lexists(target) and profiles.program(root.parent.parent, name):
        return
    stage = Path(tempfile.mkdtemp(prefix=".install-", dir=root))
    try:
        env = profiles.profile_env(name, stage)
        env.update(profiles.setup_proxies())
        if name == "agy":
            if not shutil.which("bash") or not shutil.which("curl"):
                raise SetupError("tools")
            with _http_opener(profiles.PACKAGES[name], block_redirects=True).open(profiles.PACKAGES[name], timeout=15) as response:
                script = response.read(500001)
            if len(script) > 500000 or not script.startswith(b"#!"):
                raise SetupError("install_failed")
            installer = stage / "install.sh"
            installer.write_bytes(script)
            args = ["bash", str(installer)]
        else:
            if not shutil.which("npm") or not shutil.which("node"):
                raise SetupError("npm")
            # npm 12 needs an explicit project policy to link native binaries.
            policy = {"private": True, "allowScripts": {profiles.PACKAGES[name]: True}}
            (stage / "package.json").write_text(json.dumps(policy), encoding="utf-8")
            env.update(NPM_CONFIG_USERCONFIG=os.devnull, NPM_CONFIG_UPDATE_NOTIFIER="false")
            args = ["npm", "install", "--prefix", str(stage), "--no-audit", "--no-fund", "--no-save",
                    "--registry=https://registry.npmjs.org/", "--include=optional", profiles.PACKAGES[name]]
        code, _ = _run(job, args, stage, env, 240)
        binary = profiles.binary(stage, name)
        if code or not binary.is_file() or not binary.resolve().is_relative_to(stage.resolve()) or not os.access(binary, os.X_OK):
            raise SetupError("install_failed")
        if _run(job, [str(binary), "--version"], stage, env, 20)[0]:
            raise SetupError("install_failed")
        # No tasks may start or lose their executable during a repair.
        previous = root / (".previous-" + uuid.uuid4().hex)
        with store.tx() as c:
            profiles.require_idle(c, name)
            job.guard()
            if os.path.lexists(target):
                target.rename(previous)
            try:
                stage.rename(target)
                if not profiles.program(root.parent.parent, name):
                    raise SetupError("install_failed")
            except BaseException:
                if target.exists():
                    target.rename(stage)
                if os.path.lexists(previous):
                    previous.rename(target)
                raise
        if previous.is_symlink() or previous.is_file():
            previous.unlink(missing_ok=True)
        elif previous.exists():
            shutil.rmtree(previous, ignore_errors=True)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _check_native(job: Job, program: str, folder: Path, env: dict, info: dict) -> str:
    name = job.name
    if name not in profiles.NATIVE:
        return "host"
    if name == "agy":
        _, help_text = _run(job, [program, "--help"], folder, env, 12)
        if profiles.interactive_only(help_text):
            return "manual"
    args = profiles.cli_args(name, info, profiles.NATIVE[name][1])
    with profiles.watch_storage(name, folder, info):
        code, output = _run(job, [program, *args], folder, env, 20)
    return profiles.native_status(name, code, output)


def _verify_key(provider: str, key: str) -> None:
    try:
        result = _check_key("opencode_go" if provider == "opencode-go" else provider, key)
    except urllib.error.HTTPError as error:
        raise SetupError({401: "rejected", 403: "permission", 429: "limited"}.get(error.code, "unavailable")) from None
    if result != "verified":
        raise SetupError("unavailable")


class AgentSetup:
    """One operation per agent. Only the initiating dialog can retrieve a sign-in prompt."""

    def __init__(self, world: Any) -> None:
        self.world = world
        self.home = world.config.home
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.closed = False

    def close(self) -> None:
        with self.lock:
            self.closed = True
            jobs = list(self.jobs.values())
            for job in jobs:
                job.cancelled = True
                job.prompt = {}
                job.code = ""
        for job in jobs:
            if job.thread:
                job.thread.join(timeout=0.5)

    def _publish(self, job: Job, info: dict) -> None:
        with self.lock:
            job.guard()
            profiles.publish(self.world.store, self.home, job.name, info, expected=job.expected)
            job.result = "verified" if "profile" in info else info["mode"]

    def _operate(self, job: Job, data: dict) -> str:
        name, action = job.name, job.action
        folder = profiles.root(self.home, name, create=True)
        if action in ("install", "repair"):
            _install(job, folder, self.world.store)
            return "installed"
        if action == "cleanup":
            profiles.cleanup(self.world.store, self.home, name)
            return "cleaned"
        if action in ("disconnect", "host"):
            if action == "host" and profiles.shared_login(name):
                raise SetupError("mac_consent")
            self._publish(job, {"mode": "off" if action == "disconnect" else "host"})
            return job.result
        program = profiles.program(self.home, name)
        if not program:
            raise SetupError("missing")
        if action == "check":
            info = profiles.account(self.home, name, unlock=True)
            if info["mode"] == "off":
                return "signed_out"
            if info.get("profile") and not (folder / info["profile"]).is_dir():
                return "signed_out"
            if info["mode"] == "terminal" and name not in profiles.NATIVE:
                return "manual"
            if not info.get("profile"):
                self.world.config.refresh()
                return _check_native(job, program, folder, profiles.host_env(self.world.config), info)
            cwd = folder / info["profile"]
            env = profiles.session_env(name, cwd, info)
            if info["mode"] == "key":
                try:
                    _verify_key(info["provider"], info["key"])
                    result = "verified"
                except SetupError as exc:
                    if str(exc) != "rejected":
                        raise
                    result = "rejected"
            else:
                result = _check_native(job, program, cwd, env, info)
            job.guard()
            marker = cwd / ".signed-out"
            if result == "verified":
                marker.unlink(missing_ok=True)
            elif result in ("signed_out", "rejected") and not os.path.lexists(marker):
                marker.touch(mode=0o600, exist_ok=False)
            return result
        profile = folder / ("profile-" + uuid.uuid4().hex)
        profile.mkdir(mode=0o700)
        try:
            info = profiles.new_session(name, profile)
            if name in profiles.KEYS:
                provider, key, model = (data.get(k) for k in ("provider", "key", "model"))
                if not all(isinstance(v, str) for v in (provider, key, model)) or provider not in profiles.KEYS[name]:
                    raise SetupError("invalid")
                if not re.fullmatch(r"[!-~]{8,4096}", key) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,119}", model):
                    raise SetupError("invalid")
                _verify_key(provider, key)
                info.update(mode="key", provider=provider, key=key, model=model)
            else:
                if profiles.shared_login(name):
                    if data.get("confirm_mac_session") is not True:
                        raise SetupError("mac_consent")
                    with self.world.store.tx() as c:
                        profiles.require_idle(c, name)
                        if profiles.revision(profiles.account(self.home, name)) != job.expected:
                            raise profiles.AccountChanged()
                env = profiles.session_env(name, profile, info)
                current = "signed_out"
                if name == "agy":
                    status = _check_native(job, program, profile, env, info)
                    if status == "manual":
                        raise SetupError("manual")
                    if profiles.shared_login(name):
                        if status == "unavailable":
                            raise SetupError("mac_unavailable")
                        current = status
                if current != "verified":
                    args = profiles.cli_args(name, info, profiles.NATIVE[name][0])
                    code, _ = _run(job, [program, *args], profile, {**env, "BROWSER": "false"}, 600, login=True)
                    job.prompt = {}
                    profiles.check_storage(name, profile, info, after_run=True)
                    if code or _check_native(job, program, profile, env, info) != "verified":
                        raise SetupError("signin_failed")
                info["mode"] = "native"
            self._publish(job, info)
            return job.result
        finally:
            if job.result != "verified" and profiles.account(self.home, name).get("profile") != profile.name:
                shutil.rmtree(profile, ignore_errors=True)

    def _worker(self, job: Job, data: dict) -> None:
        try:
            with profiles.session_guard(self.home, job.name, shared=job.action == "check"):
                result = self._operate(job, data)
        except SetupError as exc:
            result = str(exc)
        except profiles.SessionBusy:
            result = "busy"
        except profiles.ActiveTask:
            result = "active_task"
        except profiles.AccountChanged:
            result = "changed"
        except profiles.CleanupPending:
            result = "cleanup_pending"
        except profiles.FileFallback:
            result = "reconnect"
        except profiles.KeychainUnavailable:
            result = "keychain"
        except credentials.StorageError:
            result = "vault"
        except Exception:
            result = "install_failed" if job.action in ("install", "repair") else "unavailable"
        with self.lock:
            job.code = ""
            job.prompt = {}
            job.result = result

    def handle(self, data: dict) -> dict:
        name, action = data.get("name"), data.get("action")
        if not isinstance(name, str) or name not in profiles.PACKAGES or os.name == "nt":
            raise SetupError("invalid")
        with self.lock:
            job = self.jobs.get(name)
            if self.closed:
                raise SetupError("expired")
            if action in ("install", "repair", "login", "check", "disconnect", "host", "cleanup"):
                if job and not job.result:
                    raise SetupError("busy")
                job = Job(name, action)
                if action in ("login", "disconnect", "host"):
                    try:
                        job.expected = profiles.revision(profiles.account(self.home, name))
                    except (ValueError, TypeError, OSError):
                        raise SetupError("vault") from None
                self.jobs[name] = job
                job.thread = threading.Thread(target=self._worker, args=(job, data), name=f"agent-setup-{name}", daemon=True)
                job.thread.start()
            elif action in ("poll", "cancel", "code"):
                if not job or job.token != data.get("ticket"):
                    raise SetupError("expired")
                if action == "cancel" and not job.result:
                    job.cancelled = True
                    job.code, job.prompt = "", {}
                if action == "code":
                    code = data.get("code")
                    if (not job.prompt or job.submitted or job.cancelled or name not in ("claude", "agy")
                            or not isinstance(code, str) or not re.fullmatch(r"[!-~]{1,2048}", code)):
                        raise SetupError("invalid")
                    job.submitted, job.prompt, job.code = True, {}, code
            else:
                raise SetupError("invalid")
            if job.result:
                return {"result": job.result, "agent": profiles.describe(self.home, name)}
            return {"ticket": job.token, **({} if job.cancelled else job.prompt)}
