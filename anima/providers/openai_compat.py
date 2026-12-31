"""OpenAI Chat Completions compatible adapter.

Works with Splash, Unsloth Studio, LM Studio, llama.cpp server, vLLM, OpenRouter, and OpenAI.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, http_json, safe_json_loads, split_think_tags


def _convert_messages(system: str, messages: list[dict[str, Any]], reasoning_field: str = "reasoning_content") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.get("text") or ""}
            if msg.get("thinking"):
                entry[reasoning_field] = msg["thinking"]
            tcalls = msg.get("tool_calls") or []
            if tcalls:
                entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for tc in tcalls
                ]
                if not entry["content"]:
                    entry["content"] = None
            out.append(entry)
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": msg.get("tool_call_id", ""),
                "content": str(msg.get("content", "")),
            })
        else:
            text_val = str(msg.get("text") or msg.get("content") or "")
            images = msg.get("images") or []
            if images:
                parts: list[dict[str, Any]] = []
                if text_val:
                    parts.append({"type": "text", "text": text_val})
                for img in images:
                    b64 = img.get("data_b64") or ""
                    mime = img.get("mime_type") or "image/jpeg"
                    if b64:
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": "user", "content": text_val})
    return out


def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for t in tools
    ]


def complete_openai_compat(
    *,
    base_url: str,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    api_key: str = "",
    max_tokens: int = 4096,
    temperature: float | None = 0.75,
    reasoning_effort: str = "",
    timeout: float = 300.0,
    local: bool = False,
    extra_body: dict[str, Any] | None = None,
    reasoning_field: str = "reasoning_content",
) -> Reply:
    url = base_url.rstrip("/") + "/chat/completions"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": _convert_messages(system, messages, reasoning_field),
        "max_tokens": max_tokens,
    }
    if not local and re.match(r"o\d|gpt-[5-9]", model.lower()):  # OpenAI's reasoning models take neither of the two
        payload["max_completion_tokens"] = payload.pop("max_tokens")
    elif temperature is not None:
        payload["temperature"] = temperature
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = _convert_tools(tools)
        payload["tool_choice"] = "auto"
    if extra_body:
        payload.update(extra_body)

    try:
        data = http_json(url, headers=headers, payload=payload, timeout=timeout, bypass_proxy=local)
    except ProviderError as exc:
        # DeepSeek and Kimi want the thought of each turn with a call back, also if another model has written it, or if there was none. Groq and others
        # know no such field, and refuse a conversation that a thinking model has begun.
        if (reasoning_field != "reasoning_content" or exc.status not in (400, 422) or "reasoning_content" not in str(exc)
                or not any(one["role"] == "assistant" for one in payload["messages"])):
            raise
        # Some quote what they refuse, and a thought can hold the word `missing`.
        wanted = re.search(r"must be passed back|missing", str(exc), re.IGNORECASE) and not re.search(r"not permitted|unsupported|unknown|unrecognized|unexpected", str(exc), re.IGNORECASE)
        payload["messages"] = [one if one["role"] != "assistant" else {"reasoning_content": "(not kept)", **one} if wanted
                               else {key: value for key, value in one.items() if key != "reasoning_content"} for one in payload["messages"]]
        data = http_json(url, headers=headers, payload=payload, timeout=timeout, bypass_proxy=local)
    choices = data.get("choices") or []
    choice = choices[0] if choices else {}
    if error := data.get("error") or choice.get("error") or choice.get("finish_reason") == "error":  # OpenRouter says so with status 200
        said = error if isinstance(error, dict) else {"message": error}
        code = said["code"] if isinstance(said.get("code"), int) else None
        raise ProviderError(f"{url} reported an error{f' {code}' if code else ''}: {str(said.get('message') or error)[:500]}",
                            status=code, retryable=code in (None, 408, 429, 500, 502, 503, 504, 529) or "failed_generation" in str(error))
    if not choices:
        raise ProviderError(f"Empty choices returned by {url}")

    msg = choice.get("message") or {}
    raw_content = msg.get("content") or ""
    if isinstance(raw_content, list):
        raw_content = "".join(
            part.get("text", "") for part in raw_content if isinstance(part, dict)
        )
    visible, tag_thinking = split_think_tags(str(raw_content))
    api_thinking = str(msg.get(reasoning_field) or msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
    thinking = "\n\n".join(p for p in (api_thinking, tag_thinking) if p).strip()

    tool_calls: list[ToolCall] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")
        args = safe_json_loads(fn.get("arguments"))
        tool_calls.append(ToolCall(id=tc_id, name=name, arguments=args))

    usage_raw = data.get("usage") or {}
    usage = Usage(
        input_tokens=int(usage_raw.get("prompt_tokens") or 0),
        output_tokens=int(usage_raw.get("completion_tokens") or 0),
    )
    return Reply(
        text=visible.strip(),
        thinking=thinking,
        tool_calls=tool_calls,
        stop_reason="refusal" if msg.get("refusal") and not visible.strip() and not tool_calls else str(choice.get("finish_reason") or "stop"),
        usage=usage,
        raw_assistant=msg,
    )


def with_load_state(models: list[dict[str, Any]], base_url: str, *, api_key: str = "", timeout: float = 2.5) -> list[dict[str, Any]]:
    """The usual list of LM Studio holds all models on the disk. Only its own one says which of them is loaded, and which cannot talk."""
    try:
        data = http_json(base_url.rstrip("/").removesuffix("/v1") + "/api/v0/models", method="GET", timeout=timeout, bypass_proxy=True,
                         headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
        known = {row["id"]: row for row in data["data"]}
        return [dict(one, loaded=known[one["id"]]["state"] == "loaded") if one["id"] in known else one
                for one in models if known.get(one["id"], {}).get("type") != "embeddings"]
    except (ProviderError, KeyError, TypeError):  # another version
        return models


def list_openai_compat_models(
    base_url: str,
    *,
    api_key: str = "",
    timeout: float = 2.5,
    local: bool = True,
) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/models"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = http_json(url, method="GET", headers=headers, timeout=timeout, bypass_proxy=local)
    rows = data.get("data") or []
    models: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or "").strip()
        if not mid or row.get("task"):
            continue
        loaded = row.get("loaded")
        if loaded is None and isinstance(row.get("status"), dict):
            loaded = row["status"].get("value") == "loaded"
        ctx = row.get("context_length") or row.get("max_model_len")
        if ctx is None and isinstance(row.get("meta"), dict):
            ctx = row["meta"].get("n_ctx")
        models.append({
            "id": mid,
            "loaded": bool(loaded) if isinstance(loaded, bool) else None,
            "context_length": int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
        })
    return models
