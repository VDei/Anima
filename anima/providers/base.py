"""Shared data structures and helpers for model providers."""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from ..tools.web import proxy_handlers


class ProviderError(RuntimeError):
    """Raised when a model provider call fails."""

    def __init__(
        self, message: str, *, retryable: bool = False, status: int | None = None, unreachable: bool = False, retry_after: float = 0.0,
        content_blocked: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.content_blocked = content_blocked
        self.retry_after = retry_after  # seconds, if the provider has named a time
        self.unreachable = unreachable  # nobody has read the request
        self.waits = False  # another model may take this request as it is, once it is back
        self.failures: list[tuple[str, ProviderError | None]] = []  # of each model that was asked. None: it still rests from an earlier one

    @property
    def rejected_input(self) -> bool:
        """A refusal specific to this input rather than a provider outage."""
        if self.unreachable or self.retryable:
            return False
        if self.content_blocked or self.status == 413:
            return True
        if self.status not in (400, 403, 422):
            return False
        # 403 can be an account restriction, 400/422 can be invalid model
        # settings. None of those failures depend on the selected episodes.
        reason = str(self).lower().replace("_", " ").replace("-", " ")
        return bool(re.search(
            r"\b(content (?:policy|filter\w*|moderation)|prohibited content|safety (?:policy|filter\w*|system)|"
            r"(?:input|prompt|request|content|message) (?:was |is |has been )?flagged|"
            r"maximum context length|context length exceeded|(?:input|prompt|request) (?:is )?too long)\b",
            reason,
        ))

    @property
    def refused(self) -> bool:
        """The provider may object to this very request: too long, over the limit per minute, no pictures, flagged."""
        return not self.unreachable and self.status in (400, 403, 404, 413, 422, 429, 500)

    @property
    def outage(self) -> bool:
        """The provider seems to be away, or to turn down everybody: another request would fare no better."""
        return self.unreachable or self.status in (401, 402, 403, 404, 429) or (self.status or 0) >= 502

    @property
    def too_long(self) -> bool:
        """The conversation does not fit into the window of the model."""
        return self.status in (400, 413) and bool(re.search(r"context|too long|input length", str(self), re.IGNORECASE))

    @property
    def wants_no_tools(self) -> bool:
        """The model cannot call any. So says Ollama, OpenRouter, or vLLM without its option for them. She can still write, see LETTER_OFFER in episode.py."""
        return self.status in (400, 404) and any(said in str(self) for said in ("does not support tools", "support tool use", "--enable-auto-tool-choice"))


def _storable(value: Any) -> Any:
    """Half an emoji, which a model can write as \\ud83d, can be neither saved nor sent."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except UnicodeEncodeError:
        return json.loads(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    signature: str = ""  # Gemini's record of the thought behind the call, to be sent back with it

    def __post_init__(self) -> None:
        # Small models write `recall<|channel|>commentary`, `functions.recall` or `recall:0`. Another model would refuse the conversation with it.
        name = re.sub(r"<\|.*|:\d+\Z", "", str(_storable(self.name)), flags=re.DOTALL).strip().removeprefix("functions.")
        self.name, self.arguments = re.sub(r"[^\w-]", "_", name, flags=re.ASCII)[:64] or "_", _storable(self.arguments)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class Reply:
    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    raw_assistant: dict[str, Any] | None = None
    without_tools: bool = False  # the model cannot call any, so it was asked without them
    alternative_unavailable: bool = False  # another model could still take this input after recovery

    def __post_init__(self) -> None:
        self.text, self.thinking, self.raw_assistant = _storable(self.text), _storable(self.thinking), _storable(self.raw_assistant)


VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    effort: str = ""

    @property
    def full(self) -> str:
        base = f"{self.provider}:{self.model}"
        return f"{base}@{self.effort}" if self.effort else base


def _split_effort_suffix(raw: str) -> tuple[str, str]:
    """Extract optional trailing `@effort` (none|minimal|low|medium|high|xhigh|default|auto).

    Leaves unknown `@...` suffixes (e.g. `@4bit`, `@q8_0`) intact as part of the model ID.
    """
    if "@" not in raw:
        return raw, ""
    head, tail = raw.rsplit("@", 1)
    eff = tail.strip().lower()
    if eff in VALID_REASONING_EFFORTS or (eff == "max" and head.partition(":")[0].strip().lower() == "opencode_go"):
        return head.strip(), eff
    if eff in ("default", "auto"):
        return head.strip(), ""
    return raw, ""


def parse_model_spec(spec: str) -> ModelSpec:
    """Parse 'provider:model[@effort]' into ModelSpec. Defaults to 'unsloth' if no prefix."""
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("Model specification cannot be empty")
    cleaned, effort = _split_effort_suffix(cleaned)
    if not cleaned:
        raise ValueError("Model specification cannot be empty")
    if ":" in cleaned:
        prov, model = cleaned.split(":", 1)
        prov = prov.strip().lower()
        model = model.strip()
        if prov and model:
            return ModelSpec(provider=prov, model=model, effort=effort)
        if prov and not model:
            raise ValueError(f"Missing model name in specification '{spec}'")
    # Infer provider for common bare cloud model names
    lower = cleaned.lower()
    if lower.startswith("claude-"):
        return ModelSpec(provider="anthropic", model=cleaned, effort=effort)
    if lower.startswith("gemini-"):
        return ModelSpec(provider="gemini", model=cleaned, effort=effort)
    if lower.startswith(("gpt-", "o1-", "o3-", "o4-")):
        return ModelSpec(provider="openai", model=cleaned, effort=effort)
    return ModelSpec(provider="unsloth", model=cleaned, effort=effort)


_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)


def split_think_tags(text: str) -> tuple[str, str]:
    """Extract <think>...</think> blocks into (visible_text, thinking_text)."""
    first = re.search(r"</?think>", text or "", re.IGNORECASE)
    if not first:
        return text, ""
    if first[0].startswith("</"):  # the template of the model has opened it already
        text = f"<think>{text}"
    thoughts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        chunk = match.group(1).strip()
        if chunk:
            thoughts.append(chunk)
        return ""

    visible = _THINK_RE.sub(_collect, text).strip()
    # Handle unclosed <think> tag (e.g. truncated generation)
    lower = visible.lower()
    idx = lower.find("<think>")
    if idx != -1:
        thoughts.append(visible[idx + 7:].strip())
        visible = visible[:idx].strip()
    return visible, "\n\n".join(thoughts)


def safe_json_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw, strict=False)  # local models put real line breaks into a text
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"_raw_invalid_json": raw}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so API keys and Bearer tokens never leak to redirected hosts."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to protect provider credentials",
            headers,
            fp,
        )


class _Watched:
    """A connection whose other end is asked for a sign of life. A computer that falls asleep in the middle of an answer says goodbye to nobody.
    One that is only busy answers by itself."""

    def connect(self) -> None:
        super().connect()  # type: ignore[misc]
        for level, name, value in ((socket.SOL_SOCKET, "SO_KEEPALIVE", 1), (socket.IPPROTO_TCP, "TCP_KEEPIDLE", 30), (socket.IPPROTO_TCP, "TCP_KEEPALIVE", 30),
                                   (socket.IPPROTO_TCP, "TCP_KEEPINTVL", 10), (socket.IPPROTO_TCP, "TCP_KEEPCNT", 3)):
            with contextlib.suppress(AttributeError, OSError):  # not every system has all of them
                self.sock.setsockopt(level, getattr(socket, name), value)  # type: ignore[attr-defined]


class _HTTPConnection(_Watched, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_Watched, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: Any) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)


def time_named(said: str) -> float:
    """The seconds after which a refusal invites to ask again: `"retryDelay": "35s"` from Google, or "try again in 1m2.5s" from OpenAI. 0 without them."""
    found = re.search(r"(?:retryDelay\W+|try again in )((?:\d+(?:\.\d+)?(?:h|ms|m|s))+)", said, re.IGNORECASE)
    if not found or "PerDay" in said:  # if the quota of a day is used up, Google names a few seconds, too
        return 0.0
    parts = re.findall(r"([\d.]+)(h|ms|m|s)", found[1].lower())
    return 1 + sum(float(number) * {"h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit] for number, unit in parts)  # Google leaves out the part of a second


def http_json(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 180.0,
    bypass_proxy: bool = False,
) -> dict[str, Any]:
    """Perform a JSON HTTP/HTTPS request using pure stdlib."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", "User-Agent": "Anima/1.0"}  # some services turn away the usual name of urllib
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    handlers: list[Any] = [_NoRedirectHandler(), _HTTPHandler()]
    # A server of his own network speaks plain http. The services outside speak https, and there the proxy decides where a name leads.
    if bypass_proxy or url.startswith("http://") and proxy_handlers(url):
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        ctx = ssl.create_default_context()
        handlers.append(_HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)

    try:
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(4096).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        # Groq answers so if the model has spoilt a call of its own. The same request works the next time.
        retryable = exc.code in {408, 409, 425, 429, 500, 502, 503, 504, 529} or exc.code == 400 and "failed_generation" in err_body
        after = str((exc.headers or {}).get("Retry-After") or "").strip()
        raise ProviderError(
            f"HTTP {exc.code} from {url}: {err_body or exc.reason}",
            retryable=retryable,
            status=exc.code,
            retry_after=float(after) if after.isdecimal() else time_named(err_body),
        ) from None
    except urllib.error.URLError as exc:
        # A server that hangs up while we are still sending usually finds the request too large (413).
        hung_up = isinstance(exc.reason, (BrokenPipeError, ConnectionResetError))
        raise ProviderError(f"Connection failed ({url}): {exc.reason}", retryable=True,
                            unreachable=not hung_up, status=413 if hung_up else None) from None
    except TimeoutError:
        raise ProviderError(f"Request timed out ({url})", retryable=True, status=408) from None
    except (OSError, http.client.HTTPException) as exc:  # HTTPException: e.g. a reply cut off mid-body
        raise ProviderError(f"Network error ({url}): {exc}", retryable=True) from None
    except ValueError as exc:  # e.g. "Invalid header value b'Bearer sk-...\\r'": do not repeat it, it quotes the API key
        raise ProviderError(f"Cannot send a request to {url} ({type(exc).__name__}): check the URL and the API key") from None

    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise ProviderError(f"Invalid JSON from {url}: {exc}") from None
    if not isinstance(data, dict):
        return {"data": data}
    return data
