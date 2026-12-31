"""Universal ModelRouter: routes calls to any local or cloud backend and discovers local models."""

from __future__ import annotations

import copy
import hashlib
import logging
import re
import socket
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from ..config import PROVIDER_PRESETS, Config
from ..tools.web import redact_all_secrets
from . import opencode_go
from .anthropic import complete_anthropic
from .base import ProviderError, Reply, parse_model_spec
from .chatgpt import ApiKey, ChatGPTAuth, complete_chatgpt, needs_responses
from .gemini import complete_gemini
from .ollama import complete_ollama, list_ollama_models
from .openai_compat import complete_openai_compat, list_openai_compat_models, with_load_state

log = logging.getLogger("anima.router")


def utc_now() -> str:
    """Two model outcomes in separate processes can fall in the same second."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


_REFUSAL_FINISH_REASONS = {"content_filter", "refusal", "safety", "prohibited_content", "recitation", "blocklist", "spii", "escalation", "pup_limited_disabled"}
_REFUSAL_PHRASES = (
    "i cannot assist with",
    "i can't assist with",
    "i cannot help with",
    "i can't help with",
    "i'm unable to assist",
    "i'm unable to help",
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i cannot comply with",
    "i can't comply with",
    "against my guidelines",
    "violates our usage policies",
    "usage policy",
    "safety guidelines",
    "as an ai language model",
    "as an ai, i cannot",
    "не можу допомогти з цим",
    "не можу з цим допомогти",
    "не можу виконати цей запит",
    "не можу виконати ваш запит",
    "не можу виконати це прохання",
    "суперечить політиці використання",
    "порушує політику використання",
    "суперечить моїм правилам",
    "порушує мої правила",
)


def is_model_refusal(reply: Reply) -> bool:
    """Detect boilerplate LLM policy/censorship refusal (never triggers when tools were called)."""
    fr = str(reply.stop_reason or "").strip().lower()
    if fr in _REFUSAL_FINISH_REASONS:
        return True
    if reply.tool_calls:
        return False
    txt = str(reply.text or "").strip().lower()
    if not txt or len(txt) > 900:
        return False
    return any(phrase in txt for phrase in _REFUSAL_PHRASES)


def _accepted(reply: Reply, spec: str) -> Reply:
    """Many services turn a request down with status 200, an empty reply, and only a word at its end that says so.

    If the reply ends in the middle of a call, half a letter or half a command stands in it.
    """
    reason = str(reply.stop_reason or "").strip().lower()
    if reason in _REFUSAL_FINISH_REASONS or reason in ("language", "other") and not reply.tool_calls and not reply.text:
        raise ProviderError(f"{spec} refused the request ({reply.stop_reason})", status=400,
                            content_blocked=reason in _REFUSAL_FINISH_REASONS)
    return reply


def _numbered_calls(messages: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    """Every service has its own rules for the ids of calls. Those of another model are numbered in a form that all of them take."""
    out: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    for i, turn in enumerate(messages):
        if turn.get("role") == "assistant":
            foreign = str(turn.get("model") or model).partition("@")[0] != model.partition("@")[0]
            ids = {call["id"]: f"call{i:03}{n:02}" for n, call in enumerate(turn.get("tool_calls") or [])} if foreign else {}
            if ids:
                turn = dict(turn, tool_calls=[dict(call, id=ids[call["id"]]) for call in turn["tool_calls"]])
        elif turn.get("tool_call_id") in ids:
            turn = dict(turn, tool_call_id=ids[turn["tool_call_id"]])
        out.append(turn)
    return out


def _days_between(one: str, other: str) -> float:
    return (datetime.fromisoformat(other) - datetime.fromisoformat(one)).total_seconds() / 86_400


def _tcp_reachable(url: str, timeout: float = 1.5) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname
        if not host:
            return True
        port = p.port or (443 if p.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ModelRouter:
    """Routes completion calls by 'provider:model' and discovers running local servers."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.chatgpt = ChatGPTAuth(config.home)
        self._state_lock = threading.RLock()
        self._tls = threading.local()
        self._resolved_urls: dict[str, str] = {}
        self._resolved_for: dict[str, tuple[Any, ...]] = {}  # configured URLs the resolved one was picked from
        self._cooldowns: dict[str, tuple[float, Any]] = {}  # model_spec -> monotonic timestamp until retry, and the way_to() it that got there
        self._in_vain: dict[str, float] = {}     # the same for a model that was asked in its cooldown, and had not recovered
        self.lost: dict[str, dict[str, str]] = {}  # models that have failed since they have answered, see away(). World keeps it over a restart
        self._recovered_specs: dict[str, str] = {}  # model_spec -> utc_now() when answered in this process

    @property
    def _last_resolved_spec(self) -> str:
        return str(getattr(self._tls, "last_resolved_spec", "") or "")

    @_last_resolved_spec.setter
    def _last_resolved_spec(self, value: str) -> None:
        self._tls.last_resolved_spec = str(value or "")

    def clear_cooldown(self, model_spec: str | None = None) -> None:
        with self._state_lock:
            if model_spec is None:
                self._cooldowns.clear()
                self._in_vain.clear()
            else:
                self._cooldowns.pop(model_spec, None)
                self._in_vain.pop(model_spec, None)

    def away(self, model_spec: str = "", *, days: int = 0) -> dict[str, dict[str, str]]:
        """The models that do not answer: `since` when, the `last` time, and what was `said`. A key that was revoked would go unnoticed, and the backup can
        be the one that costs. With `days` those that have failed for so long, and lately: he can have left one alone since."""
        with self._state_lock:
            lost = {spec: dict(one) for spec, one in self.lost.items() if model_spec in ("", spec)}
        return {spec: one for spec, one in lost.items() if one["way"] == self._mark_of(spec) and (
            not days or _days_between(one["since"], one["last"]) >= days and _days_between(one["last"], utc_now()) < 1)}

    def _mark_of(self, model_spec: str) -> str:
        """Another one as soon as he has entered another key or address. What was said before counts no more then."""
        return hashlib.sha256(repr(self.way_to(model_spec)).encode()).hexdigest()

    def _note_failure(self, model_spec: str, exc: ProviderError) -> None:
        said, now, way = redact_all_secrets(" ".join(str(exc).split()))[:300], utc_now(), self._mark_of(model_spec)  # a sign-in can have ended with this request
        with self._state_lock:
            before = self.lost.get(model_spec) or {}
            since = min(before["since"], now) if before.get("way") == way else now  # the clock can have been fast
            self.lost[model_spec] = {"since": since, "last": now, "said": said, "way": way}
            # A successful earlier step still ends the previous outage.
            # World reconciles both timestamps at the next checkpoint.
        if said[:60] != before.get("said", "")[:60]:
            log.warning("%s does not answer, so the next model is asked: %s", model_spec, said)

    def has_answered(self, model_spec: str) -> None:
        """It is in order, or he has chosen it anew."""
        with self._state_lock:
            self.lost.pop(model_spec, None)
            self._recovered_specs[model_spec] = utc_now()

    def _in_cooldown(self, model_spec: str) -> bool:
        with self._state_lock:
            until, way = self._cooldowns.get(model_spec, (0.0, None))
        return time.monotonic() < until and way == self.way_to(model_spec)  # he may have entered another key since

    def _asked_in_vain(self, model_spec: str) -> bool:
        with self._state_lock:
            return time.monotonic() < self._in_vain.get(model_spec, 0.0)

    def _mark_in_vain(self, model_spec: str, seconds: float = 60.0) -> None:
        with self._state_lock:
            self._in_vain[model_spec] = time.monotonic() + seconds

    def _mark_cooldown(self, model_spec: str, exc: ProviderError, way: tuple[Any, ...]) -> None:
        # 429 / quota -> until the time that the service has named, or 30 min; no loaded local model -> 60s; offline -> 3 min cooldown
        if exc.status == 429:
            seconds = min(1800.0, exc.retry_after or 1800.0)
        elif "no loaded model" in str(exc).lower():
            seconds = 60.0
        else:
            seconds = 180.0
        with self._state_lock:
            self._cooldowns[model_spec] = time.monotonic() + seconds, way
            if exc.status == 408:  # the next one would wait as long for it
                self._in_vain[model_spec] = self._cooldowns[model_spec][0]

    def complete_with_failover(
        self,
        candidates: list[str],
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.75,
        max_tokens: int | None = None,
        timeout: float | None = None,
        may_cut: bool = False,
    ) -> tuple[Reply, str]:
        """Try ordered model candidates with automatic failover on offline/quota errors.

        Returns (reply, model_spec_actually_used). Those that cannot call tools are asked without them if no other one has answered.
        `may_cut` lets Ollama leave out what is too long, for callers that could not make it shorter themselves. The others hear of it before
        another model is asked, if it is the one that he has chosen: it is there, and the next can be a paid one that would get every further step.
        """
        cut = {"may_cut": True} if may_cut else {}
        ordered = [m.strip() for m in dict.fromkeys(candidates) if m and m.strip()]
        if not ordered:
            raise ProviderError("No model configured")
        if len(ordered) == 1:
            spec = ordered[0]
            request = {"system": system, "messages": messages, "tools": tools, "temperature": temperature, "max_tokens": max_tokens, **cut}
            try:
                try:
                    reply = self.complete(spec, **request, **({"timeout": timeout, "retries": 0} if timeout else {}))
                except ProviderError as exc:
                    if (exc.status != 429 or timeout or exc.retry_after > 60
                            or self._in_cooldown(spec) or self._asked_in_vain(spec)):  # it has said so before
                        raise
                    # A limit per minute is soon over. Otherwise the letter would wait ten minutes, or lose its pictures.
                    time.sleep(exc.retry_after or 20.0)
                    self._mark_in_vain(spec, 600.0)
                    reply = self.complete(spec, **request, retries=0)
                    self.clear_cooldown(spec)
                reply = _accepted(reply, spec)
            except ProviderError as exc:
                if tools and exc.wants_no_tools:  # it can at least write
                    reply, used_spec = self.complete_with_failover(
                        ordered, system=system, messages=messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout, **cut)
                    reply.without_tools = True
                    return reply, used_spec
                exc.failures = [(spec, exc)]
                raise
            self.has_answered(spec)
            return reply, (self._last_resolved_spec or spec)

        # Those in cooldown come last, but before the caller cuts a letter short for the others. If all are, the usual order holds.
        active = [m for m in ordered if not self._in_cooldown(m)]
        plan = [*active, *(m for m in ordered if m not in active and not self._asked_in_vain(m))] or ordered
        regular = list(active or plan)
        once_more = [m for m in active if m != regular[-1]]  # the last one gets its second attempt at once
        errors: list[tuple[str, ProviderError]] = []
        refused_fallback: tuple[Reply, str] | None = None

        resting = set(ordered).difference(active)

        def result(reply: Reply, used: str) -> tuple[Reply, str]:
            # A refusal in ordinary text can accompany a provider error
            # or cooldown. Preserve that distinction for consolidation.
            reply.alternative_unavailable = bool(resting) or any(
                not error.rejected_input for _, error in errors)
            return reply, used

        with_tools = bool(tools)
        for idx, spec in enumerate(plan):
            resting.discard(spec)
            is_last = idx == len(plan) - 1
            mute = [name for name, said in errors if tools and said.wants_no_tools]
            way = self.way_to(spec)  # he can change it while he waits for this very answer
            try:
                reply = _accepted(self.complete(
                    spec,
                    system=system,
                    messages=messages,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    retries=1 if spec == regular[-1] else 0,
                    **cut,
                ), spec)
                reply.without_tools = with_tools and not tools
                used_spec = self._last_resolved_spec or spec
                self.clear_cooldown(spec)
                self.has_answered(spec)
                if is_last and not mute or not is_model_refusal(reply):
                    return result(reply, used_spec)
                # Keep this healthy model out of cooldown, but try next (e.g. uncensored local) model for this turn
                refused_fallback = refused_fallback or (reply, used_spec)
            except ProviderError as exc:
                errors.append((spec, exc))
                self._note_failure(spec, exc)
                if exc.too_long and not may_cut and spec == ordered[0] and self._snapshot(parse_model_spec(spec).provider)[0].get("kind") == "ollama":
                    self.clear_cooldown(spec)
                    exc.failures = list(errors)
                    raise
                if exc.status in (400, 413, 422):  # what it does not like is this request, and it may take the next one
                    self.clear_cooldown(spec)
                elif spec in active:
                    self._mark_cooldown(spec, exc, way)
                else:  # its rest gets no longer, but it is not asked again so soon
                    self._mark_in_vain(spec)
                unread = all(one.outage or not one.refused or one.wants_no_tools for _, one in errors)
                again = next((one for one in errors if one[1].retry_after <= 60 and (one[0] in active and unread if one[1].status == 429 else (
                    one[0] in once_more and one[1].retryable and one[1].status != 408))), None)
                mute = [name for name, said in errors if tools and said.wants_no_tools]
                if is_last and again and refused_fallback is None:
                    # If nobody has read this request, a limit per minute is soon over. And an overloaded service, a line that was gone for a moment, or a call
                    # that the model has spoilt is no reason to let the letter wait or to cut it, only because the backup is asleep. So ask once more, as above.
                    time.sleep(again[1].retry_after or (20.0 if again[1].status == 429 else 2.0))
                    errors.remove(again)
                    (active if again[1].status == 429 else once_more).remove(again[0])
                    plan.append(again[0])
                    continue
            if is_last and mute:  # no model that can call tools has given an answer. These can at least write
                tools, errors = None, [one for one in errors if one[0] not in mute]
                plan += mute
        if refused_fallback is not None:
            return result(*refused_fallback)
        errors.sort(key=lambda one: plan.index(one[0]))  # in the order in which they were asked first
        # An objection to the request says more than another model that is away, or that is still over its limit.
        said = [exc for spec, exc in errors if spec in regular or (exc.refused and exc.status != 429)]
        objection = max(reversed(said), key=lambda exc: (exc.refused, not exc.unreachable))
        objection.failures = [*errors, *((spec, None) for spec in ordered if spec not in plan)]
        raise objection

    def clear_resolved_url(self, provider: str) -> None:
        with self._state_lock:
            self._resolved_for.pop(provider, None)
            self._resolved_urls.pop(provider, None)

    def _snapshot(self, provider: str) -> tuple[dict[str, Any], str]:
        with self.config.locked():
            self.config.refresh()
            return copy.deepcopy(self.config.provider_settings(provider)), self.config.get_api_key(provider)

    def _check_snapshot(self, provider: str, settings: dict[str, Any], api_key: str) -> None:
        if self._snapshot(provider) != (settings, api_key):
            raise ProviderError(f"Provider '{provider}' changed during the request. Retry with current settings.",
                                retryable=True)

    def way_to(self, model_spec: str) -> tuple[Any, ...]:
        """What a request to this model depends on: its address, the key, the sign-in to ChatGPT."""
        spec = parse_model_spec(model_spec)
        settings, api_key = self._snapshot(spec.provider)
        account = self.chatgpt.status() if settings.get("kind") == "chatgpt" else {}
        return spec.full, settings, api_key, account.get("connected"), account.get("auth_epoch")

    def problem_with(self, model_spec: str, *, key_too: bool = False) -> str:
        """Why this model cannot work here, or "". With `key_too` also if only its key or the sign-in is missing, which can still come."""
        spec = parse_model_spec(model_spec)
        provider, model = spec.provider, spec.model
        settings, api_key = self._snapshot(provider)
        known = {**PROVIDER_PRESETS, **self.config.providers}
        if provider not in known:
            return f"There is no provider '{provider}'. Known are {', '.join(known)}."
        if provider == "opencode_go":
            if why := opencode_go.configuration_problem(settings, model, api_key, key_too=key_too):
                return why
            if api_key and not key_too:  # explicit selection, before replacing the resident's model
                try:
                    opencode_go.require_model(spec, [], 6.0)
                except ProviderError as exc:
                    return str(exc)
            return ""
        # A name alone is looked for on Unsloth Studio. That is right for qwen3-30b, but after `/model claude` nobody would ever answer. Full names have a number.
        if provider == "unsloth" and ":" not in model_spec and model.lower() != "auto" and (" " in model or not re.search(r"\d", model) or re.match(r"(?i)(?:claude|sonnet|opus|haiku|gemini|chatgpt|gpt|o)-?\d", model)):
            return (f"'{model}' is not the full name of a model. Write provider:model, for example anthropic:claude-opus-5-6, or unsloth:{model} if you mean that. "
                    f"Known providers are {', '.join(known)}.")
        if key_too and settings["kind"] == "chatgpt" and not self.chatgpt.status()["connected"]:
            return "ChatGPT is not connected here."
        own_server = settings["base_url"] != PROVIDER_PRESETS.get(provider, settings)["base_url"]  # which need not want a key
        if key_too and not api_key and (settings["kind"] in ("anthropic", "gemini") or settings["api_key_env"] and not settings["local"] and not own_server):
            return f"There is no API key for {provider} here."
        return ""

    @staticmethod
    def _route_key(settings: dict[str, Any]) -> tuple[Any, ...]:
        return (settings.get("kind"), settings.get("local"), settings.get("base_url"),
                *(settings.get("fallback_urls") or ()))

    def _resolve_base_url(self, provider: str, settings: dict[str, Any], api_key: str) -> str:
        route = self._route_key(settings)
        with self._state_lock:
            if self._resolved_for.get(provider) != route:
                self._resolved_urls.pop(provider, None)
                self._resolved_for[provider] = route
            cached = self._resolved_urls.get(provider)
        if cached is not None:
            return cached
        primary = str(settings.get("base_url") or "")
        fallbacks = list(settings.get("fallback_urls") or [])
        if not settings.get("local") or not fallbacks:
            return primary
        for url in [primary, *fallbacks]:
            self._check_snapshot(provider, settings, api_key)
            try:
                if settings.get("kind") == "ollama":
                    list_ollama_models(url, timeout=1.5)
                else:
                    list_openai_compat_models(url, api_key=api_key, timeout=1.5, local=True)
                with self._state_lock:
                    if self._resolved_for.get(provider) == route:
                        self._resolved_urls[provider] = url
                return url
            except ProviderError:
                continue
        return primary

    def _resolve_auto_model(
        self,
        provider: str,
        kind: str,
        base_url: str,
        api_key: str,
        *,
        local: bool,
    ) -> str:
        """Resolve `<local_provider>:auto` to the currently loaded model on that server.

        Never forces an unloaded model into VRAM: if the server reports explicit `loaded`
        flags (Unsloth Studio) and all models are unloaded, raises a retryable
        ProviderError so failover cleanly switches to cloud. LM Studio is asked all the same:
        it unloads a model after an hour of silence and loads one again when it is needed.
        """
        if not base_url:
            raise ProviderError(
                f"Provider '{provider}' does not support `:auto` model resolution.",
                retryable=False,
            )
        timeout = 4.0 if provider == "unsloth" else 2.5
        if kind == "ollama":
            rows = list_ollama_models(base_url, timeout=timeout)
        else:
            rows = list_openai_compat_models(base_url, api_key=api_key, timeout=timeout, local=local)
            rows = with_load_state(rows, base_url, api_key=api_key, timeout=timeout) if provider == "lmstudio" else rows
        if not rows:
            raise ProviderError(
                f"Local server '{provider}' at {base_url} reported no loaded model.",
                retryable=True, unreachable=True,
            )
        # Prefer any model explicitly marked loaded=True (Unsloth Studio / LM Studio)
        for row in rows:
            if row.get("loaded") is True:
                return str(row["id"])
        # If the server tracks loaded status explicitly and EVERY model is unloaded, do not force-load one
        if provider != "lmstudio" and any(row.get("loaded") is False for row in rows):
            raise ProviderError(
                f"Local server '{provider}' at {base_url} currently has no loaded model.",
                retryable=True, unreachable=True,
            )
        return str(rows[0]["id"])

    def complete(
        self,
        model_spec: str,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.75,
        max_tokens: int | None = None,
        retries: int = 2,
        timeout: float | None = None,
        may_cut: bool = False,
    ) -> Reply:
        spec = parse_model_spec(model_spec)
        settings, api_key = self._snapshot(spec.provider)
        kind = str(settings.get("kind") or "openai")
        go = spec.provider == "opencode_go"
        if go:
            if problem := opencode_go.configuration_problem(settings, spec.model, api_key, key_too=True):
                raise ProviderError(problem, unreachable=True)
        base_url = self._resolve_base_url(spec.provider, settings, api_key)
        self._check_snapshot(spec.provider, settings, api_key)
        if settings.get("local") and base_url and not _tcp_reachable(base_url, timeout=1.5):
            with self._state_lock:
                self._resolved_urls.pop(spec.provider, None)  # it may come back at its other address
            raise ProviderError(
                self.problem_with(model_spec) or f"Local server '{spec.provider}' at {base_url} is unreachable (host offline or sleeping).",
                retryable=True, unreachable=True,
            )
        model_id = spec.model
        if model_id.strip().lower() == "auto":
            self._check_snapshot(spec.provider, settings, api_key)
            model_id = self._resolve_auto_model(
                spec.provider, kind, base_url, api_key, local=bool(settings.get("local"))
            )
        self._last_resolved_spec = (
            f"{spec.provider}:{model_id}@{spec.effort}" if spec.effort else f"{spec.provider}:{model_id}"
        )
        tokens, usual = int(max_tokens or settings.get("max_tokens") or 4096), int(settings.get("max_tokens") or 4096)
        timeout = timeout or float(settings.get("timeout") or 300.0) * max(1.0, tokens / usual)  # twice as many take twice as long
        tool_list = tools or []
        messages = _numbered_calls(messages, self._last_resolved_spec)

        last_err: ProviderError | None = None
        for attempt in range(retries + 1):
            route, temp, extra = kind, temperature, settings.get("extra_body")
            if go:
                model = opencode_go.require_model(spec, messages, timeout)
                route = model["recommended_api"]
                base_url = opencode_go.API_BASES[route]
                if route in ("messages", "generate-content"):
                    base_url = base_url.rsplit("/", 1)[0]  # these adapters append the API version
                temp = temperature if model["temperature_supported"] else None
                extra = None  # arbitrary overrides must never substitute an unchecked model
            self._check_snapshot(spec.provider, settings, api_key)
            try:
                if route == "chatgpt":
                    return complete_chatgpt(
                        self.chatgpt,
                        model=model_id,
                        system=system,
                        messages=messages,
                        tools=tool_list,
                        reasoning_effort=spec.effort,
                        timeout=timeout,
                    )
                if (go and route == "responses") or (route == "openai" and needs_responses(base_url, model_id)):
                    return complete_chatgpt(
                        ApiKey(base_url, api_key),
                        model=model_id,
                        system=system,
                        messages=messages,
                        tools=tool_list,
                        max_tokens=tokens,
                        reasoning_effort=spec.effort,
                        timeout=timeout,
                        extra_body=extra,
                    )
                if route == "ollama":
                    return complete_ollama(
                        base_url=base_url,
                        model=model_id,
                        system=system,
                        messages=messages,
                        tools=tool_list,
                        max_tokens=tokens,
                        num_ctx=int(settings.get("num_ctx") or 32768),
                        temperature=temperature,
                        reasoning_effort=spec.effort,
                        timeout=timeout,
                        may_cut=may_cut,
                    )
                if route == "anthropic" or (go and route == "messages"):
                    return complete_anthropic(
                        base_url=base_url,
                        model=model_id,
                        system=system,
                        messages=messages,
                        tools=tool_list,
                        api_key=api_key,
                        max_tokens=tokens,
                        temperature=temp,
                        catalog_effort=go,
                        reasoning_effort=spec.effort,
                        timeout=timeout,
                    )
                if route == "gemini" or (go and route == "generate-content"):
                    return complete_gemini(
                        base_url=base_url,
                        model=model_id,
                        system=system,
                        messages=messages,
                        tools=tool_list,
                        api_key=api_key,
                        max_tokens=tokens,
                        temperature=temp,
                        reasoning_effort=spec.effort,
                        catalog_effort=go,
                        timeout=timeout,
                    )
                return complete_openai_compat(
                    base_url=base_url,
                    model=model_id,
                    system=system,
                    messages=messages,
                    tools=tool_list,
                    api_key=api_key,
                    max_tokens=tokens,
                    temperature=temp,
                    reasoning_effort=spec.effort,
                    timeout=timeout,
                    local=bool(settings.get("local")),
                    extra_body=extra,
                    reasoning_field=(model["reasoning_field"] if go else "") or "reasoning_content",
                )
            except ProviderError as exc:
                last_err = opencode_go.RequestError(exc) if go else exc
                if not exc.retryable or attempt >= retries or exc.status == 408:  # the same request would take as long again, and is paid for again
                    if go:
                        break  # raise outside the handler so the original body is absent even from __context__
                    raise
                time.sleep(min(2.0 * (attempt + 1), 6.0))
        assert last_err is not None
        raise last_err

    def discover_local_models(self) -> list[dict[str, Any]]:
        """Probe local servers (Splash, Unsloth, Ollama, LM Studio, llama.cpp) and list available models."""
        models, _ = self._probe_local()
        return models

    def _probe_local(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        found: list[dict[str, Any]] = []
        auth_needed: list[dict[str, Any]] = []
        for name in ("splash", "unsloth", "ollama", "lmstudio", "llamacpp"):
            settings, api_key = self._snapshot(name)
            urls = [str(settings.get("base_url") or ""), *list(settings.get("fallback_urls") or [])]
            for url in urls:
                if not url:
                    continue
                if self._snapshot(name) != (settings, api_key):
                    break
                try:
                    probe_timeout = 6.0 if name == "unsloth" else 2.0
                    if settings.get("kind") == "ollama":
                        rows = list_ollama_models(url, timeout=probe_timeout)
                    else:
                        rows = list_openai_compat_models(url, api_key=api_key, timeout=probe_timeout, local=True)
                        rows = with_load_state(rows, url, api_key=api_key, timeout=probe_timeout) if name == "lmstudio" else rows
                    with self.config.locked():
                        if self._snapshot(name) != (settings, api_key):
                            break
                        with self._state_lock:
                            self._resolved_urls[name] = url
                            self._resolved_for[name] = self._route_key(settings)
                    if rows:
                        loaded_row = next((r for r in rows if r.get("loaded") is True), None)
                        active_row = loaded_row or (rows[0] if not any(r.get("loaded") is False for r in rows) else None)
                        found.append({
                            "spec": f"{name}:auto",
                            "provider": name,
                            "model": f"auto ({active_row['id']})" if active_row else "auto (active loaded)",
                            "base_url": url,
                            "loaded": True if active_row else None,
                            "context_length": active_row.get("context_length") if active_row else None,
                            "local": True,
                        })
                    for row in rows:
                        found.append({
                            "spec": f"{name}:{row['id']}",
                            "provider": name,
                            "model": row["id"],
                            "base_url": url,
                            "loaded": row.get("loaded"),
                            "context_length": row.get("context_length"),
                            "local": True,
                        })
                    break
                except ProviderError as exc:
                    if exc.status in (401, 403):
                        auth_needed.append({
                            "provider": name,
                            "base_url": url,
                            "status": exc.status,
                            "hint": (
                                f"{name} is running at {url} but requires an API key "
                                f"(set {settings.get('api_key_env') or 'API key'} in Settings, or enable Keyless API Access)."
                            ),
                        })
                        break
                    continue
        return found, auth_needed

    def catalog(self) -> dict[str, Any]:
        """Return discovered local models plus cloud presets with key availability."""
        local_models, auth_needed = self._probe_local()
        cgpt_status = self.chatgpt.status()
        cgpt_models: list[str] = ["chatgpt:gpt-6.2-sol", "chatgpt:gpt-6.1-terra", "chatgpt:gpt-6-luna"]
        if cgpt_status["connected"]:
            try:
                live = self.chatgpt.list_models(timeout=5.0)
                if live:
                    cgpt_models = [f"chatgpt:{m['id']}" for m in live[:10]]
            except ProviderError:
                pass
        cloud_presets = [
            {
                "provider": "chatgpt",
                "configured": cgpt_status["connected"],
                "examples": cgpt_models,
            },
            {
                "provider": "anthropic",
                "configured": bool(self.config.get_api_key("anthropic")),
                "examples": ["anthropic:claude-sonnet-5-6", "anthropic:claude-opus-5-6"],
            },
            {
                "provider": "gemini",
                "configured": bool(self.config.get_api_key("gemini")),
                "examples": ["gemini:gemini-3.5-flash-lite", "gemini:gemini-3.8-flash"],
            },
            {
                "provider": "openai",
                "configured": bool(self.config.get_api_key("openai")),
                "examples": ["openai:gpt-6.2-sol", "openai:gpt-6-luna"],
            },
            {
                "provider": "openrouter",
                "configured": bool(self.config.get_api_key("openrouter")),
                "examples": ["openrouter:anthropic/claude-sonnet-4.5", "openrouter:qwen/qwen3-32b"],
            },
        ]
        if self.config.get_api_key("opencode_go"):
            try:
                catalog = opencode_go.fetch_catalog()
                models = [m for m in catalog["models"] if m["compat"] == "compatible"]
                status = catalog["status"]
            except ProviderError:
                status, models = "unavailable", []
            cloud_presets.append({
                "provider": "opencode_go", "configured": True, "status": status,
                "examples": [m["spec"] for m in models], "models": models,
            })
        return {
            "default_model": self.config.default_model,
            "local": local_models,
            "auth_required": auth_needed,
            "chatgpt": cgpt_status,
            "cloud": cloud_presets,
        }
