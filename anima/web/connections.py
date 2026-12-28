"""Public connection metadata and explicit read-only checks for the settings page."""

from __future__ import annotations

import base64
import imaplib
import json
import re
import smtplib
import ssl
import urllib.error
import urllib.request
from contextlib import suppress
from typing import Any

from ..channels.email_channel import server_and_port
from ..channels.telegram import wrong_setting
from ..config import PROVIDER_PRESETS, Config
from ..core.cli_agents import AGENTS, installed
from ..tools.web import _http_opener

# Keys in this table are stable UI identifiers. Never use a client-supplied
# attribute name to read or clear config fields.
FIELDS = {
    "email": "email_app_password", "telegram": "telegram_bot_token", "github": "github_token",
    "typesafe": "typesafe_api_key", "groq": "groq_api_key", "tavily": "tavily_api_key",
    "computer": "computer_use_token", "browser": "browser_bridge_token", "federation": "federation_token",
    "google_tts": "google_tts_api_key", "google_tts_2": "google_tts_api_key_2", "google_tts_3": "google_tts_api_key_3",
}
MODELS = {"openai", "anthropic", "gemini", "openrouter", "splash", "unsloth", "lmstudio", "llamacpp"}
ALIASES = MODELS | {"github", "typesafe", "groq", "tavily", "google_tts", "google_tts_2"}
NEW_FIELDS = ("email_app_password", "google_tts_api_key", "google_tts_api_key_2", "google_tts_api_key_3", "browser_bridge_token")
CHECK_URLS = {
    "anthropic": "https://api.anthropic.com/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models",
    "openai": "https://api.openai.com/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/key",
    "groq": "https://api.groq.com/openai/v1/models",
    "github": "https://api.github.com/user",
    "tavily": "https://api.tavily.com/usage",
    "telegram": "https://api.telegram.org/bot{token}/getMe",
    **{key: "https://texttospeech.googleapis.com/v1/voices" for key in FIELDS if key.startswith("google_tts")},
}


def _credential(cfg: Config, name: str) -> str:
    if name in MODELS:
        return cfg.get_api_key(name)
    if name.startswith("google_tts"):
        slot = {"google_tts": "key1", "google_tts_2": "key2", "google_tts_3": "key3"}[name]
        return dict(cfg.get_google_tts_keys()).get(slot, "")
    return {
        "github": cfg.get_github_token, "telegram": cfg.get_telegram_token, "email": cfg.get_email_password,
        "tavily": cfg.get_tavily_api_key, "groq": cfg.get_groq_api_key, "typesafe": cfg.get_typesafe_key,
        "computer": cfg.get_computer_use_token, "browser": cfg.get_browser_bridge_token, "federation": cfg.get_federation_token,
    }[name]()


def overview(cfg: Config) -> dict[str, Any]:
    """Only for the settings dialog. Listing a service never contacts it."""
    sources = {}
    with cfg.locked():
        cfg.refresh()
        for name in MODELS | FIELDS.keys():
            saved = (name in FIELDS and getattr(cfg, FIELDS[name])) or (name in ALIASES and cfg.api_keys.get(name))
            sources[name] = "saved" if saved else "external" if _credential(cfg, name) else "none"
        agents = {name: {"installed": bool(installed(agent)), "full": name in cfg.cli_agents_full_access}
                  for name, agent in AGENTS.items()}
    return {"sources": sources, "agents": agents, "checks": [*CHECK_URLS, "email"]}


def public_url(value: str) -> str:
    """A URL with embedded credentials or a query belongs outside the page."""
    value = (value or "").strip()
    return value if re.fullmatch(r"https?://[^\s/?#@]+(?:/[^\s?#]*)?", value, re.I) else ""


def validate_edit(cfg: Config, data: dict) -> str:
    removed = data.get("remove_credentials", [])
    if not isinstance(removed, list) or not all(isinstance(k, str) and (k in MODELS or k in FIELDS) for k in removed):
        return "Unknown connection."
    keys = data.get("api_keys")
    replacements = {str(k).strip().lower() for k, v in keys.items() if isinstance(v, str) and v.strip()} if isinstance(keys, dict) else set()
    for name in removed:
        if data.get(FIELDS.get(name, "")) or name in replacements:
            return "Choose either replacement or removal for each key."
    for field in NEW_FIELDS:
        if field in data and (not isinstance(data[field], str) or not _valid_secret(data[field].strip())):
            return "Leave the field blank to keep the current value, or use Remove."
    for field in ("browser_bridge_url", "computer_use_remote_url", "searxng_url"):
        if field in data and (not isinstance(data[field], str) or data[field].strip() != public_url(data[field])):
            return "Enter an HTTP or HTTPS address without credentials or a query."
    if {"email_imap_port", "email_smtp_port", "email_imap_host", "email_smtp_host"} & data.keys():
        try:
            if any(not 1 <= port <= 65535 for _, port in _account(cfg, data)[2:]):
                return "Invalid email port."
        except (ValueError, TypeError, OverflowError):
            return "Invalid email port."
    if cfg.email_app_password and "email" not in removed and not data.get("email_app_password"):
        if _account(cfg, data) != _account(cfg, {}):
            return "Enter the app password again for the new mail account or server."
    return ""


def apply_edit(cfg: Config, data: dict) -> bool:
    """Part of the settings transaction. An empty field never requests removal."""
    changed = False
    for key in NEW_FIELDS:
        if key in data:
            setattr(cfg, key, data[key].strip())
            changed = True
    if "browser_bridge_url" in data:
        cfg.browser_bridge_url = data["browser_bridge_url"].strip()
        changed = True
    for name in data.get("remove_credentials", []):
        if name in FIELDS:
            setattr(cfg, FIELDS[name], "")
        if name in ALIASES:
            cfg.api_keys = {k: v for k, v in cfg.api_keys.items() if k != name}
        changed = True
    return changed


def _valid_secret(value: str) -> bool:
    return bool(value) and len(value) <= 8192 and not re.search(r"[\x00-\x1f\x7f]", value)


def _account(cfg: Config, data: dict) -> tuple:
    def field(name: str) -> str:
        return str(data.get(name, getattr(cfg, name)) or "").strip()

    def endpoint(protocol: str) -> tuple[str, int]:
        port = int(data.get(f"email_{protocol}_port", getattr(cfg, f"email_{protocol}_port")))
        return server_and_port(field(f"email_{protocol}_host").lower(), port)

    return field("email_address"), field("email_username") or field("email_address"), endpoint("imap"), endpoint("smtp")


def _check_mail(account: tuple, password: str) -> str:
    address, user, (host, port), (outgoing, send_port) = account
    if not host or not user or "@" not in address or not _valid_secret(user):
        return "mail_fields"
    for server, number in ((host, port), (outgoing, send_port)):
        if server and (not 0 < number <= 65535 or not re.fullmatch(r"[\w.:-]{1,253}", server)):
            return "mail_fields"
    ctx = ssl.create_default_context()
    try:
        box = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=8)
        try:
            if (user + password).isascii():
                box.login(user, password)
            else:
                box.authenticate("PLAIN", lambda _: f"\0{user}\0{password}".encode())
            if box.select("INBOX", readonly=True)[0] != "OK":
                return "mail_inbox"
        finally:
            with suppress(Exception):
                box.logout()
    except imaplib.IMAP4.abort:
        return "imap"
    except imaplib.IMAP4.error:
        return "imap_login"
    except (OSError, ValueError):
        return "imap"
    if not outgoing:
        return "inbox_only"
    try:
        smtp = (smtplib.SMTP_SSL(outgoing, send_port, context=ctx, timeout=8) if send_port == 465
                else smtplib.SMTP(outgoing, send_port, timeout=8))
        try:
            if send_port != 465:
                smtp.starttls(context=ctx)
            if (user + password).isascii():
                smtp.login(user, password)
            else:
                smtp.ehlo_or_helo_if_needed()
                code, _ = smtp.docmd("AUTH", "PLAIN " + base64.b64encode(f"\0{user}\0{password}".encode()).decode())
                if code != 235:
                    return "smtp_login"
        finally:
            smtp.close()
    except smtplib.SMTPAuthenticationError:
        return "smtp_login"
    except (OSError, ValueError):
        return "smtp"
    return "verified"


def _check_key(name: str, secret: str) -> str:
    # Each provider has a fixed read-only endpoint. Never send a stored
    # credential to a URL from a form, or return a provider body/error.
    url = CHECK_URLS[name]
    headers = {"Accept": "application/json"}
    if name == "telegram":
        if wrong_setting(secret, ""):
            return "rejected"
        url = url.format(token=secret)
    elif name == "anthropic":
        headers.update({"x-api-key": secret, "anthropic-version": "2023-06-01"})
    elif name == "gemini" or name.startswith("google_tts"):
        headers["x-goog-api-key"] = secret
    else:
        headers["Authorization"] = "Bearer " + secret
    req = urllib.request.Request(url, headers=headers)
    with _http_opener(url, block_redirects=True).open(req, timeout=8) as response:
        if response.status != 200:
            return "unavailable"
        body = json.loads(response.read(2_000_000))
        if not isinstance(body, dict) or not body or "error" in body or body.get("ok") is False:
            return "unavailable"
    return "verified"


def check(cfg: Config, data: dict) -> str:
    name = data.get("service")
    if not isinstance(name, str) or (name not in CHECK_URLS and name != "email"):
        return "unsupported"
    secret = data.get("secret", "")
    if not isinstance(secret, str):
        return "missing"
    try:
        with cfg.locked():
            cfg.refresh()
            if name in MODELS and cfg.provider_settings(name)["base_url"] != PROVIDER_PRESETS[name]["base_url"]:
                return "custom"
            if name == "email":
                account = _account(cfg, data)
                if not secret.strip() and account != _account(cfg, {}):
                    return "reenter"
            secret = secret.strip() or _credential(cfg, name)
        if not _valid_secret(secret):
            return "missing"
        return _check_mail(account, secret) if name == "email" else _check_key(name, secret)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 400 and (name == "gemini" or name.startswith("google_tts")) or exc.code == 404 and name == "telegram":
                return "rejected"
            return {401: "rejected", 403: "permission", 429: "limited"}.get(exc.code, "unavailable")
    except Exception:
        # Even a network exception can contain the bot token or provider response.
        return "unavailable"
