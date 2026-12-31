"""Configuration, home layout, and provider presets for Anima."""

from __future__ import annotations

import json
import logging
import os
import copy
import platform
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from . import credentials
from .timezones import find_zone

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("anima.config")


OPENCODE_GO_URL = "https://opencode.ai/inference/go"


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "splash": {
        "kind": "openai",
        "base_url": "http://127.0.0.1:8000/v1",
        "fallback_urls": [],
        "api_key_env": "SPLASH_API_KEY",
        "local": True,
        "timeout": 900,
        "max_tokens": 4096,
    },
    "unsloth": {
        "kind": "openai",
        "base_url": "http://127.0.0.1:8888/v1",
        "fallback_urls": ["http://127.0.0.1:8901/v1"],
        "api_key_env": "UNSLOTH_API_KEY",
        "local": True,
        "timeout": 900,
        "max_tokens": 4096,
        "extra_body": {"enable_tools": False},
    },
    "ollama": {
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "fallback_urls": [],
        "api_key_env": "",
        "local": True,
        "timeout": 900,
        "max_tokens": 4096,
        "num_ctx": 32768,
    },
    "lmstudio": {
        "kind": "openai",
        "base_url": "http://127.0.0.1:1234/v1",
        "fallback_urls": [],
        "api_key_env": "LMSTUDIO_API_KEY",
        "local": True,
        "timeout": 900,
        "max_tokens": 4096,
    },
    "llamacpp": {
        "kind": "openai",
        "base_url": "http://127.0.0.1:9931/v1",
        "fallback_urls": ["http://127.0.0.1:8080/v1"],
        "api_key_env": "LLAMACPP_API_KEY",
        "local": True,
        "timeout": 900,
        "max_tokens": 4096,
    },
    "chatgpt": {
        "kind": "chatgpt",
        "base_url": "https://api.openai.com/v1",
        "fallback_urls": [],
        "api_key_env": "",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
    "openai": {
        "kind": "openai",
        "base_url": "https://api.openai.com/v1",
        "fallback_urls": [],
        "api_key_env": "OPENAI_API_KEY",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
    "opencode_go": {
        "kind": "opencode_go",
        "base_url": OPENCODE_GO_URL,
        "fallback_urls": [],
        "api_key_env": "OPENCODE_GO_API_KEY",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
    "openrouter": {
        "kind": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "fallback_urls": [],
        "api_key_env": "OPENROUTER_API_KEY",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
    "anthropic": {
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com",
        "fallback_urls": [],
        "api_key_env": "ANTHROPIC_API_KEY",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
    "gemini": {
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "fallback_urls": [],
        "api_key_env": "GEMINI_API_KEY",
        "local": False,
        "timeout": 180,
        "max_tokens": 4096,
    },
}


def read_clock(text: str) -> tuple[int, int] | None:
    """The hour and the minute of a setting that somebody has written by hand: `07:30`, `7.30`, `7:30 pm` or `7`. None if it is no time."""
    said = re.fullmatch(r"(\d{1,2})(?:[:.h](\d\d))?(?::\d\d)?\s*(?:([ap])\.?m\.?)?", str(text).strip().lower())
    hour, minute = (int(said[1]), int(said[2] or 0)) if said else (24, 0)
    if said and said[3]:
        hour = hour % 12 + 12 * (said[3] == "p") if 0 < hour < 13 else 24
    return (hour, minute) if hour < 24 and minute < 60 else None


def _read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            k = k.strip()
            quoted = re.fullmatch(r"""\s*(["'])(.*?)\1\s*(?:#.*)?""", v)
            v = quoted[2] if quoted else re.sub(r"\s+#.*", "", v).strip().strip('"').strip("'")  # a remark behind the value is none of it, as in a shell
            if k:
                out[k] = v
    except OSError:
        pass
    return out


_ABSENT = object()  # marks a dict entry that one side of a merge does not have


ZONES = "Names look like Europe/Kyiv. Windows and Android need `pip install tzdata` in the .venv of Anima for them, and then a restart of the home."


def _merge(seen: Any, ours: Any, theirs: Any) -> Any:
    """Three-way merge of one setting: our own change wins, otherwise take theirs. Dicts merge by entry."""
    if isinstance(ours, dict) and isinstance(theirs, dict):
        seen = seen if isinstance(seen, dict) else {}
        merged = {
            key: _merge(seen.get(key, _ABSENT), ours.get(key, _ABSENT), theirs.get(key, _ABSENT))
            for key in {**theirs, **ours}
        }
        return {key: val for key, val in merged.items() if val is not _ABSENT}
    return theirs if ours == seen else ours


def _read_settings(text: str, where: Path) -> Any:
    """Of two entries with one name the last one counts in JSON. But whoever pastes a block above the empty one that stands there already means his own."""
    twice: set[str] = set()

    def entries(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for name, value in pairs:
            if name in found:
                twice.add(name)
            if name not in found or value not in ({}, [], "", None):
                found[name] = value
        return found

    settings = json.loads(text, object_pairs_hook=entries)
    if twice:
        log.warning("Two entries have the same name in %s: %s. The last one that is not empty counts, and the other one is lost with the next change.",
                    where, ", ".join(sorted(twice)))
    return settings


def default_home_dir() -> Path:
    env = os.environ.get("ANIMA_HOME")
    return Path(env).expanduser().resolve() if env else usual_home_dir()


def usual_home_dir() -> Path:
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Anima" / "home"
    return Path.home() / ".local" / "share" / "anima" / "home"


@dataclass
class Config:
    home: Path
    default_model: str = "unsloth:AtomicChat/Inkling-2-Mini-Uncensored-GGUF"
    background_model: str = ""
    fallback_model: str = ""
    ui_language: str = "en"
    ui_host: str = "127.0.0.1"
    ui_allowed_hosts: list[str] = field(default_factory=list)  # further names of the page, e.g. behind a reverse proxy
    ui_port: int = 8420
    max_steps_per_wake: int = 50
    wrapup_steps_per_wake: int = 10
    default_sleep_hours: float = 4.0
    dream_every_episodes: int = 5
    max_beings: int = 12
    max_animals: int = 6
    animal_tick_minutes: int = 30
    web_enabled: bool = True
    server_mode: bool = True
    computer_use_mode: str = "ask"       # ask (creator approves timed session) | always | off
    computer_use_backend: str = "auto"   # auto (DeskDive if installed, else native OS) | deskdive | native
    computer_use_remote_url: str = ""    # optional Tailscale bridge URL e.g. http://100.x.y.z:8425
    computer_use_token: str = field(default="", repr=False)         # shared bearer token for remote Computer Use bridge
    self_repo_path: str = ""
    embedding_model: str = ""        # e.g. ollama:bge-m3 | ollama:nomic-embed-text | gemini:gemini-embedding-2 | openai:text-embedding-3-small
    lora_base_model: str = ""        # e.g. mlx-community/Qwen2.5-14B-Instruct-4bit
    lora_auto_monthly: bool = False
    search_provider: str = "auto"    # auto (tavily -> searxng -> bing -> duckduckgo) | tavily | searxng | bing | duckduckgo
    searxng_url: str = ""            # optional private/Tailscale SearXNG base URL e.g. http://127.0.0.1:8880
    browser_bridge_url: str = ""     # optional remote Playwright bridge URL e.g. http://127.0.0.1:8426
    browser_bridge_token: str = field(default="", repr=False)   # shared bearer token for remote browser bridge
    tavily_api_key: str = field(default="", repr=False)
    tool_output_ttl_days: int = 14
    typesafe_api_key: str = field(default="", repr=False)
    google_tts_api_key: str = field(default="", repr=False)
    google_tts_api_key_2: str = field(default="", repr=False)
    google_tts_api_key_3: str = field(default="", repr=False)
    tts_voice: str = "Leda"
    tts_voice_mode: str = "auto"   # auto (being's choice or reply to voice) | always | off
    tts_speaking_rate: float = 1.0 # 0.25 .. 2.0 (1.0 = normal speed)
    tts_monthly_char_cap_per_key: int = 900_000
    groq_api_key: str = field(default="", repr=False)
    github_token: str = field(default="", repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    telegram_voice_receipt: str = ""
    web_voice_receipts: list[str] = field(default_factory=list)
    # Proactive Life Partner, Connectors, Dedicated Email, Federation, MCP & Subagents
    task_routing_enabled: bool = False
    dream_hygiene_enabled: bool = False
    life_partner_mode: bool = True
    user_timezone: str = ""                       # optional IANA timezone e.g. Europe/Kyiv (empty = system local)
    morning_briefing_enabled: bool = True
    morning_briefing_time: str = "08:30"          # HH:MM local time
    quiet_hours_start: int = 23                   # 0..23 local hour
    quiet_hours_end: int = 8                      # 0..23 local hour
    life_checkin_enabled: bool = True
    life_checkin_min_hours: float = 18.0
    connectors_enabled: bool = True               # read-only Calendar, Email, GitHub, News, Custom connectors & MCP
    calendar_ics_paths: list[str] = field(default_factory=list)
    calendar_ics_urls: list[str] = field(default_factory=list)
    calendar_cli_cmd: str = ""                    # optional whitelisted read-only CLI command
    email_channel_enabled: bool = True
    email_imap_host: str = ""
    email_imap_port: int = 993
    email_smtp_host: str = ""
    email_smtp_port: int = 587
    email_address: str = ""
    email_username: str = ""
    email_app_password: str = field(default="", repr=False)
    email_allowed_senders: list[str] = field(default_factory=list)
    email_maildir_path: str = ""                  # optional local .eml folder (self-hosted maildir / offline tests)
    email_triage_enabled: bool = True
    federation_enabled: bool = True
    federation_instance_name: str = ""
    federation_token: str = field(default="", repr=False)
    federation_listen_host: str = "127.0.0.1"     # dedicated auth-only federation listener (bind to Tailscale IP)
    federation_listen_port: int = 8427
    federation_max_per_hour: int = 60             # 0 = unlimited
    federation_cooldown_seconds: int = 5          # 0 = no cooldown
    subagent_max_concurrent: int = 3
    subagent_max_steps: int = 25
    subagent_wrapup_steps: int = 5
    # Agent CLIs that a resident may start as background tasks: claude | codex | agy | qwen | opencode. Empty = off. Needs Server Mode
    cli_agents: list[str] = field(default_factory=list)
    cli_agents_full_access: list[str] = field(default_factory=list)  # those that run without their own limits, as if she had typed them in a shell
    cli_agents_env: list[str] = field(default_factory=list)          # names of variables that they get beside the usual ones, e.g. HTTPS_PROXY
    cli_agents_minutes: int = 30                                     # the most that a task may take
    cli_agents_max_concurrent: int = 1
    providers: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    api_keys: dict[str, str] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)
    # Settings as last seen on disk: tells a change made here from one made by another process.
    _agent_policy_only: bool = field(default=False, init=False, repr=False, compare=False)
    _synced: dict[str, Any] = field(default_factory=dict, init=False, repr=False, compare=False)
    _raw: dict[str, Any] = field(default_factory=dict, init=False, repr=False, compare=False)  # parsed config.json
    _disk_stamp: tuple[int, ...] = field(default=(), init=False, repr=False, compare=False)
    _bad_stamp: tuple[int, ...] = field(default=(), init=False, repr=False, compare=False)
    _odd_zone: str = field(default="", init=False, repr=False, compare=False)  # that was named in the log
    _assigned: set[str] = field(default_factory=set, init=False, repr=False, compare=False)  # set here since the last save

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if "_assigned" in vars(self):
            self._assigned.add(name)  # so that `anima server-mode on` is saved even where that is the default

    @contextmanager
    def locked(self) -> Iterator["Config"]:
        """Serialize concurrent config mutations across Web UI, Telegram, and background threads."""
        with self._lock:
            yield self

    @property
    def db_path(self) -> Path:
        return self.home / "anima.db"

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    @property
    def rooms_dir(self) -> Path:
        return self.home / "rooms"

    @property
    def backups_dir(self) -> Path:
        return self.home / "backups"

    @property
    def exports_dir(self) -> Path:
        return self.home / "exports"

    def provider_settings(self, name: str) -> dict[str, Any]:
        base = dict(PROVIDER_PRESETS.get(name, {
            "kind": "openai",
            "base_url": "http://127.0.0.1:8888/v1",
            "fallback_urls": [],
            "api_key_env": "",
            "local": True,
            "timeout": 900,
            "max_tokens": 4096,
        }))
        override = self.providers.get(name) or {}
        base.update(override)
        return base

    def get_api_key(self, provider_name: str) -> str:
        # 1. Explicit key in config
        if self.api_keys.get(provider_name):
            return self.api_keys[provider_name]
        # 2. Provider override api_key
        ps = self.provider_settings(provider_name)
        if ps.get("api_key"):
            return str(ps["api_key"])
        # 3. Environment variable or local .env file
        for name in self._names_of_key(provider_name):
            if key := os.environ.get(name) or self._lookup_dotenv(name):
                return key
        return ""

    def _names_of_key(self, provider_name: str) -> list[str]:
        """The variables that can hold the key of a service. One for Google can be meant for its other services, so it counts after his own for Gemini."""
        named = self.provider_settings(provider_name).get("api_key_env") or ""
        return [name for name in (named, "GOOGLE_API_KEY" if provider_name == "gemini" else "") if name]

    def get_typesafe_key(self) -> str:
        if self.typesafe_api_key:
            return self.typesafe_api_key
        if self.api_keys.get("typesafe"):
            return self.api_keys["typesafe"]
        return self._lookup_env_or_dotenv("ANIMA_TYPESAFE_API_KEY") or self._lookup_env_or_dotenv("TYPESAFE_API_KEY")

    def _lookup_env_or_dotenv(self, var: str) -> str:
        if os.environ.get(var):
            return os.environ[var].strip()
        return self._lookup_dotenv(var)

    def _lookup_dotenv(self, var: str) -> str:
        for env_file in (self.home / ".env", Path(__file__).resolve().parent.parent / ".env"):
            vals = _read_dotenv(env_file)
            if vals.get(var):
                return vals[var].strip()
        return ""

    def only_in_this_shell(self) -> list[str]:
        """The names of the keys that the home would take from the environment of this shell. A service does not have them."""
        found: list[str] = []
        probe = copy.copy(self)
        probe._lookup_env_or_dotenv = lambda var: found.append(var) or "" if os.environ.get(var) and not self._lookup_dotenv(var) else ""  # type: ignore[method-assign]
        for provider in {**PROVIDER_PRESETS, **self.providers}:
            names = self._names_of_key(provider)
            if not (self.api_keys.get(provider) or self.provider_settings(provider).get("api_key") or any(map(self._lookup_dotenv, names))):
                found += filter(os.environ.get, names)
        for getter in (probe.get_typesafe_key, probe.get_telegram_token, probe.get_google_tts_keys, probe.get_groq_api_key, probe.get_tavily_api_key, probe.get_searxng_url,
                       probe.get_federation_token, probe.get_email_password, probe.get_computer_use_token, probe.get_browser_bridge_url, probe.get_browser_bridge_token):
            getter()
        return sorted(set(found))

    def get_telegram_token(self) -> str:
        if self.telegram_bot_token.strip():
            return self.telegram_bot_token.strip()
        return self._lookup_env_or_dotenv("TELEGRAM_BOT_TOKEN")

    def has_bot(self, *, service: bool) -> bool:
        """The token can stand in the environment of the service alone. So a command, which may not know it, goes by the chat, which is saved in the settings."""
        return bool(self.get_telegram_token() or not service and str(self.telegram_chat_id or "").strip())

    def google_tts_slot(self, number: int) -> str:
        """Read a single slot for the editor, before rotation removes duplicates."""
        suffix = "" if number == 1 else f"_{number}"
        return (getattr(self, "google_tts_api_key" + suffix).strip()
                or self.api_keys.get("google_tts" + suffix, "").strip()
                or self._lookup_env_or_dotenv("GOOGLE_TTS_API_KEY" + suffix))

    def get_google_tts_keys(self) -> list[tuple[str, str]]:
        """Return ordered (slot_label, api_key) pairs for Google Cloud TTS (multi-account rotation)."""
        candidates: list[tuple[str, str]] = []
        seen = set()
        for number in (1, 2, 3):
            key = self.google_tts_slot(number)
            if key and key not in seen:
                candidates.append((f"key{number}", key))
                seen.add(key)
        return candidates

    def get_computer_use_token(self) -> str:
        if self.computer_use_token.strip():
            return self.computer_use_token.strip()
        return self._lookup_env_or_dotenv("COMPUTER_USE_TOKEN")

    def get_tavily_api_key(self) -> str:
        if self.tavily_api_key.strip():
            return self.tavily_api_key.strip()
        if self.api_keys.get("tavily"):
            return str(self.api_keys["tavily"]).strip()
        return self._lookup_env_or_dotenv("TAVILY_API_KEY")

    def get_searxng_url(self) -> str:
        if self.searxng_url.strip():
            return self.searxng_url.strip().rstrip("/")
        return self._lookup_env_or_dotenv("SEARXNG_URL").rstrip("/")

    def get_browser_bridge_url(self) -> str:
        if self.browser_bridge_url.strip():
            return self.browser_bridge_url.strip().rstrip("/")
        return self._lookup_env_or_dotenv("BROWSER_BRIDGE_URL").rstrip("/")

    def get_browser_bridge_token(self) -> str:
        if self.browser_bridge_token.strip():
            return self.browser_bridge_token.strip()
        return self._lookup_env_or_dotenv("BROWSER_BRIDGE_TOKEN")

    def get_groq_api_key(self) -> str:
        if self.groq_api_key.strip():
            return self.groq_api_key.strip()
        if self.api_keys.get("groq"):
            return str(self.api_keys["groq"]).strip()
        return self._lookup_env_or_dotenv("GROQ_API_KEY")

    def get_github_token(self) -> str:
        if self.github_token.strip():
            return self.github_token.strip()
        if self.api_keys.get("github"):
            return str(self.api_keys["github"]).strip()
        # Not from the environment: there it is mostly for `gh` or git, and it would open private repositories to all residents.
        return self._lookup_dotenv("GITHUB_TOKEN") or self._lookup_dotenv("GH_TOKEN")

    def get_timezone(self) -> Any:
        # astimezone().tzinfo captures today's offset only. Calendar arithmetic
        # needs the rules for the date of the event, including DST transitions.
        env_zone, own_zone = os.environ.get("TZ", "").lstrip(":"), str(self.user_timezone or "").strip()
        for name in (own_zone, env_zone):
            if name and (zone := find_zone(name)):
                return zone
            if name and name == own_zone and name != self._odd_zone:
                self._odd_zone = name
                log.warning("The time zone '%s' of config.json is unknown here, so the clock of this computer counts. %s", name, ZONES)
        if not env_zone or os.path.isabs(env_zone):
            try:
                with Path(env_zone or "/etc/localtime").open("rb") as localtime:
                    return ZoneInfo.from_file(localtime)
            except (OSError, ValueError):
                pass
        return datetime.now().astimezone().tzinfo or timezone.utc

    def get_federation_token(self, env_var: str = "FEDERATION_TOKEN") -> str:
        name = str(env_var or "").strip()
        if name and name != "FEDERATION_TOKEN":
            # Explicitly configured per-peer env var must NEVER silently fall back to the global token
            return self._lookup_env_or_dotenv(name)
        if self.federation_token.strip():
            return self.federation_token.strip()
        return self._lookup_env_or_dotenv("FEDERATION_TOKEN")

    def inbox_configured(self) -> bool:
        """Check required settings without contacting either mailbox provider."""
        return bool(str(self.email_maildir_path or "").strip() or (
            str(self.email_imap_host or "").strip() and str(self.email_username or self.email_address or "").strip()
            and self.get_email_password()
        ))

    def get_email_password(self) -> str:
        return self.email_app_password.strip() or self._lookup_env_or_dotenv("ANIMA_EMAIL_PASSWORD") or self._lookup_env_or_dotenv("EMAIL_PASSWORD")

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_model": self.default_model,
            "background_model": self.background_model,
            "fallback_model": self.fallback_model,
            "ui_language": self.ui_language,
            "ui_host": self.ui_host,
            "ui_allowed_hosts": self.ui_allowed_hosts,
            "ui_port": self.ui_port,
            "max_steps_per_wake": self.max_steps_per_wake,
            "wrapup_steps_per_wake": self.wrapup_steps_per_wake,
            "default_sleep_hours": self.default_sleep_hours,
            "dream_every_episodes": self.dream_every_episodes,
            "max_beings": self.max_beings,
            "max_animals": self.max_animals,
            "animal_tick_minutes": self.animal_tick_minutes,
            "web_enabled": self.web_enabled,
            "server_mode": self.server_mode,
            "computer_use_mode": self.computer_use_mode,
            "computer_use_backend": self.computer_use_backend,
            "computer_use_remote_url": self.computer_use_remote_url,
            "computer_use_token": self.computer_use_token,
            "self_repo_path": self.self_repo_path,
            "embedding_model": self.embedding_model,
            "lora_base_model": self.lora_base_model,
            "lora_auto_monthly": self.lora_auto_monthly,
            "search_provider": self.search_provider,
            "searxng_url": self.searxng_url,
            "browser_bridge_url": self.browser_bridge_url,
            "browser_bridge_token": self.browser_bridge_token,
            "tavily_api_key": self.tavily_api_key,
            "tool_output_ttl_days": int(self.tool_output_ttl_days),
            "typesafe_api_key": self.typesafe_api_key,
            "google_tts_api_key": self.google_tts_api_key,
            "google_tts_api_key_2": self.google_tts_api_key_2,
            "google_tts_api_key_3": self.google_tts_api_key_3,
            "tts_voice": self.tts_voice,
            "tts_voice_mode": self.tts_voice_mode,
            "tts_speaking_rate": max(0.25, min(2.0, float(self.tts_speaking_rate or 1.0))),
            "tts_monthly_char_cap_per_key": self.tts_monthly_char_cap_per_key,
            "groq_api_key": self.groq_api_key,
            "github_token": self.github_token,
            "telegram_bot_token": self.telegram_bot_token,
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_voice_receipt": self.telegram_voice_receipt,
            "web_voice_receipts": self.web_voice_receipts,
            "task_routing_enabled": bool(self.task_routing_enabled),
            "dream_hygiene_enabled": bool(self.dream_hygiene_enabled),
            "life_partner_mode": bool(self.life_partner_mode),
            "user_timezone": str(self.user_timezone or ""),
            "morning_briefing_enabled": bool(self.morning_briefing_enabled),
            "morning_briefing_time": str(self.morning_briefing_time or "08:30"),
            "quiet_hours_start": int(self.quiet_hours_start),
            "quiet_hours_end": int(self.quiet_hours_end),
            "life_checkin_enabled": bool(self.life_checkin_enabled),
            "life_checkin_min_hours": float(self.life_checkin_min_hours),
            "connectors_enabled": bool(self.connectors_enabled),
            "calendar_ics_paths": list(self.calendar_ics_paths),
            "calendar_ics_urls": list(self.calendar_ics_urls),
            "calendar_cli_cmd": str(self.calendar_cli_cmd or ""),
            "email_channel_enabled": bool(self.email_channel_enabled),
            "email_imap_host": str(self.email_imap_host or ""),
            "email_imap_port": int(self.email_imap_port or 993),
            "email_smtp_host": str(self.email_smtp_host or ""),
            "email_smtp_port": int(self.email_smtp_port or 587),
            "email_address": str(self.email_address or ""),
            "email_username": str(self.email_username or ""),
            "email_app_password": self.email_app_password,
            "email_allowed_senders": list(self.email_allowed_senders),
            "email_maildir_path": str(self.email_maildir_path or ""),
            "email_triage_enabled": bool(self.email_triage_enabled),
            "federation_enabled": bool(self.federation_enabled),
            "federation_instance_name": str(self.federation_instance_name or ""),
            "federation_token": str(self.federation_token or ""),
            "federation_listen_host": str(self.federation_listen_host or "127.0.0.1"),
            "federation_listen_port": int(8427 if self.federation_listen_port in (None, "") else self.federation_listen_port),
            "federation_max_per_hour": int(self.federation_max_per_hour) if self.federation_max_per_hour is not None else 60,
            "federation_cooldown_seconds": int(self.federation_cooldown_seconds) if self.federation_cooldown_seconds is not None else 5,
            "subagent_max_concurrent": int(self.subagent_max_concurrent or 3),
            "subagent_max_steps": int(self.subagent_max_steps or 25),
            "subagent_wrapup_steps": int(self.subagent_wrapup_steps) if self.subagent_wrapup_steps is not None else 5,
            "cli_agents": list(self.cli_agents),
            "cli_agents_full_access": list(self.cli_agents_full_access),
            "cli_agents_env": list(self.cli_agents_env),
            "cli_agents_minutes": int(self.cli_agents_minutes or 30),
            "cli_agents_max_concurrent": int(self.cli_agents_max_concurrent or 1),
            "providers": self.providers,
            "api_keys": self.api_keys,
        }

    def _settings(self) -> dict[str, Any]:
        """Independent copy of every persisted setting (all public fields except `home`)."""
        return {k: copy.deepcopy(v) for k, v in vars(self).items() if k != "home" and not k.startswith("_")}

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Keep two processes (CLI vs running home) from saving over each other, where the file system can lock."""
        # mutate() calls save() under the same thread's reentrant _lock.
        if fcntl is None or getattr(self, "_file_locked", False):
            yield
            return
        fd = os.open(self.home / ".config.lock", os.O_CREAT | os.O_RDONLY, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:  # e.g. some network shares
                pass
            self._file_locked = True
            yield
        finally:
            self._file_locked = False
            os.close(fd)  # also releases the lock

    def _read_changes(self) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
        """Read config.json: its raw content, the settings another process changed there, and those it says nothing about.

        Raises OSError when the file exists but cannot be read, because then nobody knows what it says.
        """
        try:
            disk = Config.load(self.home, agent_policy_only=self._agent_policy_only)
        except ValueError as exc:
            raise OSError(str(exc) if str(self.config_path) in str(exc) else f"{self.config_path}: {exc}") from exc
        changes: dict[str, Any] = {}
        absent: set[str] = set()
        for name, value in disk._synced.items():
            if name not in disk._raw or disk._raw[name] != value:  # left out, or load() rejected the value
                absent.add(name)
            elif value != self._synced.get(name, value):
                changes[name] = value
        return disk._raw, changes, absent

    def refresh(self) -> None:
        """Apply settings saved by another process, e.g. `anima server-mode off`.

        Cheap enough for every heartbeat and tool call: while the file is unchanged this is one stat().
        """
        try:
            st = self.config_path.stat()
        except OSError:
            return
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp == self._disk_stamp:
            return
        with self._lock:
            try:
                _, changes, _ = self._read_changes()
            except OSError as exc:  # try again next time, but complain once
                if stamp != self._bad_stamp:
                    log.warning("Settings changed on disk were not applied: %s", exc)
                self._bad_stamp = stamp
                return
            for name, theirs in changes.items():
                vars(self)[name] = _merge(self._synced[name], getattr(self, name), theirs)  # not set here, so not _assigned
                self._synced[name] = copy.deepcopy(theirs)
            self._disk_stamp = stamp

    def save(self) -> None:
        """Write our settings to disk without undoing what another process has changed there.

        A setting that a hand edit left out stays out until somebody sets it. A CLI process knows only the default for
        it, and a running home would take that for an order. Without a config.json a complete one is written.

        Raises OSError rather than overwrite a config.json that cannot be read, e.g. after a hand edit with a typo.
        """
        if self._agent_policy_only:
            raise OSError("A CLI agent policy snapshot cannot save home settings.")
        self.home.mkdir(parents=True, exist_ok=True)
        with self._lock, self._file_lock():
            raw, changes, absent = self._read_changes()
            merged = {name: _merge(self._synced[name], getattr(self, name), val) for name, val in changes.items()}
            ours = self.to_dict()
            if self.config_path.exists():
                for name in absent - self._assigned:
                    if getattr(self, name) == self._synced.get(name, _ABSENT):
                        ours.pop(name, None)
            credentials.write_document(self.config_path, {**raw, **ours, **merged})
            for name, val in merged.items():
                setattr(self, name, val)
            self._synced = self._settings()
            self._assigned.clear()

    def mutation_snapshot(self) -> dict[str, Any]:
        """Include explicit assignments so a failed edit cannot revive a removed key."""
        return {**self._settings(), "_assigned": self._assigned.copy()}

    def mutate(self, fn: Callable[["Config"], Any]) -> dict[str, Any]:
        """Atomically apply a config mutation in RAM and on disk; roll back RAM if save fails."""
        with self._lock:
            snapshot = None
            try:
                self.home.mkdir(parents=True, exist_ok=True)
                # Compare-and-set callbacks (e.g. first Telegram pairing)
                # must see the latest persisted owner until the save commits.
                with self._file_lock():
                    self.refresh()
                    snapshot = self.mutation_snapshot()
                    fn(self)
                    self.save()
                    return {"ok": True, "committed": True}
            except BaseException as exc:
                if snapshot is not None:
                    vars(self).update(snapshot)
                return {"ok": False, "committed": False, "error": str(exc)}

    @classmethod
    def load(cls, home: str | Path | None = None, *, agent_policy_only: bool = False) -> "Config":
        home_path = Path(home).expanduser().resolve() if home else default_home_dir()
        cfg = cls(home=home_path)
        cfg._agent_policy_only = agent_policy_only
        if cfg.config_path.exists():
            try:
                raw = _read_settings(cfg.config_path.read_text(encoding="utf-8"), cfg.config_path)
            except ValueError as exc:
                raise ValueError(f"{cfg.config_path} is not valid JSON: {exc}") from None
            if isinstance(raw, dict):
                if agent_policy_only:
                    # Keepers monitor revocation with a filtered environment. They
                    # do not need to unlock credentials, including on refresh.
                    raw = {k: raw[k] for k in ("server_mode", "cli_agents", "cli_agents_full_access") if k in raw}
                else:
                    raw = credentials.unseal(cfg.config_path, raw)
                cfg._raw = raw
                for key in (
                    "default_model", "background_model", "fallback_model",
                    "ui_language", "ui_host", "ui_allowed_hosts", "ui_port",
                    "max_steps_per_wake", "wrapup_steps_per_wake", "default_sleep_hours", "dream_every_episodes",
                    "max_beings", "max_animals", "animal_tick_minutes",
                    "web_enabled", "server_mode", "computer_use_mode", "computer_use_backend",
                    "computer_use_remote_url", "computer_use_token", "self_repo_path",
                    "embedding_model", "lora_base_model", "lora_auto_monthly", "search_provider",
                    "searxng_url", "browser_bridge_url", "browser_bridge_token", "tavily_api_key", "tool_output_ttl_days", "typesafe_api_key",
                    "google_tts_api_key", "google_tts_api_key_2", "google_tts_api_key_3", "tts_voice", "tts_voice_mode",
                    "tts_speaking_rate", "tts_monthly_char_cap_per_key", "groq_api_key", "github_token",
                    "telegram_bot_token", "telegram_chat_id", "telegram_voice_receipt", "web_voice_receipts",
                    "task_routing_enabled", "dream_hygiene_enabled", "life_partner_mode", "user_timezone", "morning_briefing_enabled", "morning_briefing_time",
                    "quiet_hours_start", "quiet_hours_end", "life_checkin_enabled", "life_checkin_min_hours",
                    "connectors_enabled", "calendar_ics_paths", "calendar_ics_urls", "calendar_cli_cmd",
                    "email_channel_enabled", "email_imap_host", "email_imap_port",
                    "email_smtp_host", "email_smtp_port", "email_address", "email_username", "email_app_password",
                    "email_allowed_senders", "email_maildir_path", "email_triage_enabled",
                    "federation_enabled", "federation_instance_name", "federation_token",
                    "federation_listen_host", "federation_listen_port",
                    "federation_max_per_hour", "federation_cooldown_seconds",
                    "subagent_max_concurrent", "subagent_max_steps", "subagent_wrapup_steps",
                    "cli_agents", "cli_agents_full_access", "cli_agents_env", "cli_agents_minutes", "cli_agents_max_concurrent",
                ):
                    # Existing partial configurations use a null server_mode
                    # to leave the running home's service setting unchanged.
                    if key == "server_mode" and raw.get(key) is None:
                        continue
                    usual = getattr(cfg, key)
                    if isinstance(usual, str) and raw.get(key) is not None and not isinstance(raw[key], str):
                        if raw[key] is False:  # as with the switches beside it
                            raw[key] = ""
                        elif isinstance(raw[key], bool) or not isinstance(raw[key], (int, float)):
                            raise ValueError(f'{key} must be a text in quotes, or "" for none')
                        raw[key] = str(raw[key])  # a number without quotes
                    if key in raw and isinstance(usual, bool) and not isinstance(raw[key], bool):
                        raise ValueError(f"{key} must be a JSON boolean (true or false)")
                    if isinstance(usual, list) and raw.get(key) not in (None, "") and not isinstance(raw[key], list):
                        raise ValueError(f'{key} must be a JSON list, for example ["..."]')
                    if isinstance(usual, (int, float)) and raw.get(key) not in (None, ""):
                        try:
                            number = float(raw[key])
                            if isinstance(raw[key], str):  # written in quotes
                                raw[key] = int(number) if isinstance(usual, int) and number == int(number) else number
                        except (TypeError, ValueError, OverflowError):
                            raise ValueError(f"{key} must be a number") from None
                    if raw.get(key) is not None and (raw[key] != "" or isinstance(usual, str)):
                        val = raw[key]
                        if key == "tool_output_ttl_days":
                            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                                val = 14
                        setattr(cfg, key, val)
                if entries := raw.get("providers"):
                    odd = "providers" if not isinstance(entries, dict) else next(
                        (f"providers.{name}" for name, one in entries.items() if one and not isinstance(one, dict)), "")
                    if odd:
                        raise ValueError(f'{odd} must be a JSON object, as in "providers": {{"splash": {{"base_url": "http://100.64.0.7:8000/v1"}}}}')
                    cfg.providers = entries
                if isinstance(raw.get("api_keys"), dict):
                    cfg.api_keys = raw["api_keys"]
        if cfg.morning_briefing_time and not read_clock(cfg.morning_briefing_time):
            log.warning("`morning_briefing_time` in config.json is %r, which is no time such as \"07:30\". The briefing comes at 08:30.", cfg.morning_briefing_time)
        cfg._synced = cfg._settings()
        cfg._assigned.clear()
        return cfg
